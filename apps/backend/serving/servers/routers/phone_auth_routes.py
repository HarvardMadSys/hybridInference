"""Optional phone registration, login, and explicit account binding."""

import asyncio
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from serving import organizations
from serving.audit import AuditActor, AuditTarget
from serving.auth import research_consent
from serving.auth.browser_sessions import complete_sign_in, hash_refresh_token, prepare_sign_in
from serving.auth.signup_policy import allowlist_is_empty, is_public_signup_enabled
from serving.config.settings import get_signup_notify_emails, settings
from serving.exceptions import AccountSuspendedError
from serving.schemas_auth import (
    LoginResponse,
    PhoneBindRequest,
    PhoneCodeRequest,
    PhoneCodeResponse,
    PhoneSignupRequest,
    PhoneSignupResponse,
    PhoneUnbindRequest,
    PhoneVerifyRequest,
    UserInfo,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_current_user,
    get_operational_store,
    user_audit_actor,
)
from serving.setup_state import refresh_setup_state
from serving.storage.phone_auth import (
    OWNER_PURPOSES,
    PHONE_LAST_SIGN_IN,
    PHONE_NOT_FOUND,
    UNRESOLVED_IP,
)
from serving.utils.email import (
    is_email_enabled,
    send_new_registration_admin_email,
    send_phone_bound_email,
)
from serving.utils.jwt import (
    create_access_token,
    create_refresh_token,
    generate_session_id,
    generate_ulid,
    get_access_token_expire_minutes,
    get_refresh_token_expire_days,
)
from serving.utils.logging import get_logger
from serving.utils.login_rate_limit import refusal_worth_recording
from serving.utils.phone_auth import hash_phone_code, phone_identity_unverified
from serving.utils.request_ip import get_client_ip, get_client_ip_info, normalize_ip_bucket
from serving.utils.signup_rate_limit import check_and_record_signup
from serving.utils.sms import is_sms_enabled, send_verification_sms
from serving.utils.turnstile import verify_turnstile_token

router = APIRouter(prefix="/phone")
logger = get_logger(__name__)

# How long recent code sends took, the provider's call included. A request
# that sends nothing -- a login code for a number with no account, a signup
# code for one that has an account -- waits as long as one of them, so the
# time to answer does not tell whether a number is registered.
_recent_send_seconds: deque[float] = deque(maxlen=32)
# Before any send has been timed.
_DEFAULT_SEND_SECONDS = 0.3


def _limit_key(request: Request) -> str | None:
    """The client address the code quotas count by: an IPv6 address by its /64.

    Counted by the raw address, a client rotating through the prefix it was
    delegated escaped every per-address quota. None when the address could
    not be resolved: every such client reads "unknown", and counting them as
    one address let any one of them use up every other one's quota.
    """
    client = get_client_ip_info(request)
    return normalize_ip_bucket(client.client_ip) if client.resolved else None


async def _wait_like_a_send() -> None:
    await asyncio.sleep(
        secrets.choice(_recent_send_seconds) if _recent_send_seconds else _DEFAULT_SEND_SECONDS
    )


def _require_enabled(op_store) -> None:
    if not is_sms_enabled():
        raise HTTPException(503, "Phone authentication is currently unavailable.")
    if not op_store:
        raise HTTPException(503, "Database not available")


async def _require_signup() -> None:
    """Refuse phone registration unless setup is complete and public signup is open.

    While first-run setup is pending this answers 503, as ``POST /auth/signup``
    does: any account completes setup, so a stranger's would leave the
    operator's ``/auth/setup/admin`` a 409 and the deployment without an
    administrator. Both registration steps call this before the captcha, the
    quotas and the SMS, so a refused request costs nothing.
    """
    if await refresh_setup_state():
        raise HTTPException(503, "This deployment has not been set up yet.")
    if not await is_public_signup_enabled():
        raise HTTPException(
            403, "Public signup is currently disabled. Please contact administrator."
        )


async def verify_phone_code(
    request: Request, body: PhoneVerifyRequest, purpose: str, op_store, user_id=None
) -> None:
    """Spend one code for *purpose*, raising 429 or 400 when it does not verify.

    429 is for the client's address alone. A number whose own window is full
    answers 400, as a number with no code does.

    An unresolved client is limited by the number's own window and the code's
    attempts alone (``ip=None``): a shared per-address window would let one
    such client keep every other one from verifying.
    """
    result = await op_store.consume_phone_code(
        phone=body.phone,
        purpose=purpose,
        user_id=user_id,
        code_hash=hash_phone_code(body.phone, purpose, user_id, body.code),
        ip=_limit_key(request),
        max_attempts=settings.sms_otp_max_attempts,
        phone_limit=settings.sms_otp_verify_per_phone_15min,
        ip_limit=settings.sms_otp_verify_per_ip_hour,
    )
    if result == "rate_limited":
        raise HTTPException(
            429,
            "Too many verification attempts. Please try again later.",
            headers={"Retry-After": "3600"},
        )
    if result != "ok":
        raise HTTPException(400, "Invalid or expired verification code.")


@router.post("/code", response_model=PhoneCodeResponse)
async def send_phone_code(
    request: Request, body: PhoneCodeRequest, op_store=Depends(get_operational_store)
) -> PhoneCodeResponse:
    """Send a purpose-bound code after policy, captcha, and durable quota checks."""
    _require_enabled(op_store)
    user_id = None
    if body.purpose == "signup":
        await _require_signup()
    elif body.purpose == "bind" or body.purpose in OWNER_PURPOSES:
        current_user = await get_current_user(request.headers.get("authorization"), op_store)
        user_id = current_user["user_id"]
    client_ip = get_client_ip(request)
    if not await verify_turnstile_token(body.turnstile_token, client_ip):
        raise HTTPException(400, "Captcha verification failed")

    existing_user = await op_store.get_user_by_phone(body.phone)
    if body.purpose == "login" and existing_user:
        user_id = existing_user["id"]
    code = f"{secrets.randbelow(1_000_000):06d}"
    challenge_id = generate_ulid()
    # A resolved client has its own address quota. Unresolved ones share a
    # budget of their own, apart from every address's and larger: one of them
    # cannot use up the rest's, and an unresolved flood still has a ceiling.
    limit_key = _limit_key(request)
    if limit_key is None:
        limit_key = UNRESOLVED_IP
        ip_hour = settings.sms_otp_send_unresolved_per_hour
        ip_day = settings.sms_otp_send_unresolved_per_day
    else:
        ip_hour = settings.sms_otp_send_per_ip_hour
        ip_day = settings.sms_otp_send_per_ip_day
    retry_after = await op_store.reserve_phone_code(
        phone=body.phone,
        purpose=body.purpose,
        user_id=user_id,
        challenge_id=challenge_id,
        code_hash=hash_phone_code(body.phone, body.purpose, user_id, code),
        ip=limit_key,
        limits={
            "cooldown": settings.sms_otp_send_cooldown_seconds,
            "expire": settings.sms_otp_expire_seconds,
            "phone_hour": settings.sms_otp_send_per_phone_hour,
            "phone_day": settings.sms_otp_send_per_phone_day,
            "ip_hour": ip_hour,
            "ip_day": ip_day,
        },
    )
    if retry_after:
        raise HTTPException(
            429,
            "Too many code requests. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    eligible = True
    if body.purpose == "login":
        eligible = bool(existing_user)
    elif body.purpose == "signup":
        eligible = existing_user is None
    elif body.purpose in OWNER_PURPOSES:
        # Only the number verified on this very account can confirm its owner.
        eligible = bool(
            existing_user and existing_user["id"] == user_id and existing_user.get("phone_verified")
        )
    elif existing_user and existing_user["id"] != user_id:
        eligible = False
    if eligible:
        started = time.monotonic()
        try:
            sent = await run_in_threadpool(send_verification_sms, body.phone, code)
        except Exception:
            # The provider may expose credentials or OTP values in exceptions.
            sent = False
        if not sent:
            await op_store.invalidate_phone_code(challenge_id)
            raise HTTPException(503, "Could not send verification code. Please try again later.")
        _recent_send_seconds.append(time.monotonic() - started)
        if not await op_store.activate_phone_code(challenge_id):
            raise HTTPException(503, "Verification code expired. Please request another code.")
    else:
        await op_store.invalidate_phone_code(challenge_id)
        await _wait_like_a_send()
    return PhoneCodeResponse(
        message="If this phone number is eligible, a verification code has been sent.",
        retry_after=settings.sms_otp_send_cooldown_seconds,
    )


@router.post("/signup", response_model=PhoneSignupResponse, status_code=201)
async def phone_signup(
    request: Request,
    body: PhoneSignupRequest,
    background_tasks: BackgroundTasks,
    op_store=Depends(get_operational_store),
) -> PhoneSignupResponse:
    """Create a verified phone identity while respecting registration approval policy."""
    _require_enabled(op_store)
    await _require_signup()
    client_ip = get_client_ip(request)
    allowed, reason = await check_and_record_signup(client_ip)
    if not allowed:
        if reason == "unresolved":
            raise HTTPException(
                503,
                "Signup is temporarily unavailable because client network provenance "
                "could not be verified.",
            )
        retry_after_by_reason = {
            "hour": 3600,
            "unresolved_hour": 3600,
            "day": 86400,
            "unresolved_day": 86400,
        }
        retry_after = retry_after_by_reason.get(reason)
        if retry_after is None:
            raise RuntimeError(f"Unexpected signup rate-limit reason: {reason!r}")
        raise HTTPException(
            429,
            "Too many signup attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )
    if not body.accepted_tos:
        raise HTTPException(400, "You must agree to the Terms of Service to create an account")
    # Before the code is spent, so a refused request leaves it usable.
    signup_consent = research_consent.signup_consent(research_consent=body.research_consent)
    if signup_consent is None:
        raise HTTPException(400, research_consent.SIGNUP_REFUSAL)
    await verify_phone_code(request, body, "signup", op_store)
    status = "active" if await allowlist_is_empty(op_store) else "pending_approval"
    user_id = generate_ulid()
    created = await op_store.create_phone_user(
        user_id=user_id,
        phone=body.phone,
        user_name=body.user_name,
        status=status,
        signup_reason=(body.use_case or "").strip() or None,
        signup_consent=signup_consent,
    )
    if not created:
        raise HTTPException(409, "Registration failed. Please try again.")
    notify_admins = settings.signup_admin_notify_enabled
    try:
        from serving.config.runtime_settings import get_runtime_settings_instance

        notify_admins = await get_runtime_settings_instance().get_bool(
            "signup_admin_notify_enabled"
        )
    except (RuntimeError, KeyError):
        pass
    if status == "pending_approval" and notify_admins and is_email_enabled():
        for notify_email in get_signup_notify_emails():
            background_tasks.add_task(
                send_new_registration_admin_email,
                to_email=notify_email,
                user_email=body.phone,
                user_name=body.user_name,
                user_id=user_id,
                use_case=body.use_case,
            )
    # Registration is unauthenticated: the requester is anonymous, and the
    # account it created is the target.
    await log_admin_action(
        op_store,
        action="create_user",
        actor=AuditActor.anonymous(client_ip),
        target=AuditTarget.user(user_id),
        details={
            "phone": body.phone,
            "user_name": body.user_name,
            "status": status,
            "requires_approval": status == "pending_approval",
            "use_case": body.use_case or None,
            "signup_consent": signup_consent,
        },
    )
    return PhoneSignupResponse(
        message="Account created successfully. Your registration is pending admin approval."
        if status == "pending_approval"
        else "Account created successfully. You can now log in.",
        user_id=user_id,
        phone=body.phone,
        requires_approval=status == "pending_approval",
    )


@router.post("/login", response_model=LoginResponse)
async def phone_login(
    request: Request,
    response: Response,
    body: PhoneVerifyRequest,
    op_store=Depends(get_operational_store),
) -> LoginResponse:
    """Consume a login code and add the account to the browser's session."""
    _require_enabled(op_store)
    user = await op_store.get_user_by_phone(body.phone)

    async def record(outcome: str, reason: str | None):
        try:
            await op_store.record_phone_login_event(
                phone=body.phone,
                email=user.get("email") if user else None,
                outcome=outcome,
                failure_reason=reason,
                user_id=user["id"] if user else None,
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
        except Exception:
            logger.warning("Phone login event could not be recorded (outcome=%s).", outcome)

    try:
        await verify_phone_code(request, body, "login", op_store, user["id"] if user else None)
    except HTTPException as exc:
        if exc.status_code != 429:
            await record("failure", "invalid_code")
        elif refusal_worth_recording(get_client_ip(request), "phone"):
            # One row a minute per address, as a password sign-in records.
            await record("failure", "rate_limited")
        raise
    if not user:
        await record("failure", "user_not_found")
        raise HTTPException(401, "Invalid phone number or verification code.")
    if user["status"] != "active":
        await record(
            "failure",
            "account_pending_approval"
            if user["status"] == "pending_approval"
            else "account_inactive",
        )
        if user["status"] == "suspended":
            raise AccountSuspendedError(user["status"], user.get("suspension_message"))
        if user["status"] == "pending_approval":
            raise HTTPException(403, "Your registration is pending admin approval.")
        raise HTTPException(403, "Account is not active. Please contact support.")
    require_verification = settings.signup_require_email_verification
    try:
        from serving.config.runtime_settings import get_runtime_settings_instance

        require_verification = await get_runtime_settings_instance().get_bool(
            "signup_require_email_verification"
        )
    except (RuntimeError, KeyError):
        pass
    if (
        require_verification and user.get("email") and not user.get("email_verified")
    ) or phone_identity_unverified(user):
        await record("failure", "identity_unverified")
        raise HTTPException(403, "Please verify your account's email before logging in.")
    if not user.get("phone_verified"):
        await record("failure", "phone_unverified")
        raise HTTPException(403, "Phone number is not verified.")
    if await organizations.signs_in_through_sso_only(op_store, user):
        # The code is good, so its holder owns the phone and is told why: the
        # identity provider of the organization decides who signs in.
        await record("failure", "sso_only")
        raise HTTPException(
            403, "This account belongs to an organization. Sign in through single sign-on."
        )
    try:
        browser = await prepare_sign_in(op_store, request, user["id"])
    except HTTPException:
        await record("failure", "browser_account_limit")
        raise
    user_role = user.get("role") or "free"
    sid = generate_session_id()
    token, jti = create_access_token(
        user_id=user["id"],
        email=user.get("email"),
        session_id=sid,
        is_admin=user_role == "admin",
        role=user_role,
    )
    auth_session_id = generate_ulid()
    created = await op_store.create_phone_session(
        session_id=auth_session_id,
        user_id=user["id"],
        phone=body.phone,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        # The browser's cookie names its browser session, never this one.
        refresh_token_hash=hash_refresh_token(create_refresh_token()),
        jti=jti,
        sid=sid,
        expires_at=datetime.now(UTC) + timedelta(days=get_refresh_token_expire_days()),
    )
    if not created:
        await record("failure", "account_inactive")
        raise HTTPException(403, "Account is not active. Please contact support.")
    await complete_sign_in(
        op_store,
        response,
        browser,
        user_id=user["id"],
        auth_session_id=auth_session_id,
        request=request,
    )
    return LoginResponse(
        access_token=token,
        expires_in=get_access_token_expire_minutes() * 60,
        user=UserInfo(
            id=user["id"],
            email=user.get("email"),
            login_name=user.get("login_name"),
            phone=user.get("phone"),
            phone_verified=user.get("phone_verified", False),
            has_password=bool(user.get("password_hash")),
            user_name=user.get("user_name"),
            role=user_role,
            status=user["status"],
            email_verified=user.get("email_verified", False),
            is_admin=user_role == "admin",
            created_at=user["created_at"],
            last_login_at=datetime.now(UTC),
            research_consent_required=await research_consent.consent_pending(op_store, user),
        ),
    )


@router.post("/bind")
async def bind_phone(
    request: Request,
    body: PhoneBindRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> dict[str, str]:
    """Bind a phone explicitly to the authenticated account without merging users.

    A bound number signs the account in with a code alone, so the owner
    confirms first (``confirm_account_owner``, purpose ``bind_phone``): a
    session lifted from a browser must not turn into a lasting way in. The
    owner is asked before the code is spent, so a wrong password leaves the
    code good for another try, and the account's verified email is told.
    """
    # Imported here: ``reauth`` spends owner codes through this module.
    from serving.servers.routers.reauth import confirm_account_owner

    _require_enabled(op_store)
    user_id = current_user["user_id"]
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row or user_row.get("status") != "active":
        raise HTTPException(403, "Account is not active. Please contact support.")
    if user_row.get("phone") and user_row.get("phone_verified"):
        raise HTTPException(409, "This account already has a verified phone number.")
    await confirm_account_owner(
        request,
        op_store,
        user_row,
        password=body.password,
        phone_code=None,
        purpose="bind_phone",
        sid=current_user.get("sid"),
    )
    await verify_phone_code(request, body, "bind", op_store, user_id)
    if not await op_store.bind_user_phone(user_id, body.phone):
        raise HTTPException(409, "Phone number cannot be bound to this account.")
    await log_admin_action(
        op_store,
        action="bind_phone",
        details={"phone": body.phone},
        actor=user_audit_actor(request, current_user),
        target=AuditTarget.user(user_id),
    )
    if user_row.get("email") and user_row.get("email_verified") and is_email_enabled():
        background_tasks.add_task(send_phone_bound_email, user_row["email"], body.phone)
    return {"message": "Phone number bound successfully."}


#: Why the owner may not remove the number that is the account's only way in:
#: no single sign-on, and no email or login name to sign in with its password.
ONLY_WAY_IN = (
    "This phone number is the only way to sign in to this account. Add an email "
    "address and a password, or connect single sign-on, before removing it."
)


@router.post("/unbind")
async def unbind_phone(
    request: Request,
    body: PhoneUnbindRequest,
    current_user=Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> dict[str, str]:
    """Remove the signed-in account's phone, confirmed by its owner.

    The owner confirms with the account's password; a member of an
    organization, whose phone signs nothing in, confirms at its identity
    provider. A code sent to the number is not accepted: the number being
    removed proves nothing about the owner, and one someone else bound must
    be removable without them. An account whose only proof is its phone sets
    a password first, and the number that is the account's only way in stays.
    Every other session of the account is signed out, so one that signed in
    with the number goes with it. Works with SMS off, when the number signs
    nothing in either.
    """
    # Imported here: ``reauth`` spends owner codes through this module.
    from serving.servers.routers.reauth import confirm_account_owner

    if not op_store:
        raise HTTPException(503, "Database not available")
    user_id = current_user["user_id"]
    user_row = await op_store.get_user_by_id(user_id)
    if not user_row or user_row.get("status") != "active":
        raise HTTPException(403, "Account is not active. Please contact support.")
    phone = user_row.get("phone")
    if not phone:
        raise HTTPException(404, "This account has no phone number.")
    if not user_row.get("password_hash") and not await organizations.signs_in_through_sso_only(
        op_store, user_row
    ):
        raise HTTPException(400, "Set a password before removing your phone number.")
    await confirm_account_owner(
        request,
        op_store,
        # Never the number's own code: the password, or the identity provider.
        {**user_row, "phone": None, "phone_verified": False},
        password=body.password,
        phone_code=None,
        purpose="unbind_phone",
        sid=current_user.get("sid"),
    )
    outcome = await op_store.unbind_user_phone(user_id, phone, keep_last_sign_in=True)
    if outcome == PHONE_NOT_FOUND:
        raise HTTPException(404, "This account has no phone number.")
    if outcome == PHONE_LAST_SIGN_IN:
        raise HTTPException(409, ONLY_WAY_IN)
    revoked = await op_store.revoke_user_sessions(user_id, except_sid=current_user.get("sid"))
    await log_admin_action(
        op_store,
        action="unbind_phone",
        details={"phone": phone, "sessions_revoked": revoked},
        actor=user_audit_actor(request, current_user),
        target=AuditTarget.user(user_id),
    )
    return {"message": "Phone number removed."}
