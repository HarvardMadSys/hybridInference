"""Single sign-on through an external identity provider (``/auth/sso/*``).

The browser leaves for the provider and comes back, so two things carry a
sign-in across that trip: a row in ``sso_flows`` found by the hash of the
``state`` value, and a cookie that binds the row to the browser that started
it. The row is claimed once, and only by a request that carries that cookie to
the provider the sign-in was started at; any other request leaves it as it was.
Whatever the answer, the callback ends in a redirect to a console page
with at most an error code; nothing the provider said travels in a URL.

The console's access token lives in page memory and travels in the
``Authorization`` header, which a navigation cannot carry. So every write here
that acts for a signed-in account is a ``POST`` with that header; the callback,
a navigation, acts only on what the flow row recorded when it was started.

No other host may set these cookies. One that could would bind its own flow to
someone else's browser, and finish its sign-in there, or leave an identity of
its own waiting to be linked. So their names take ``__Host-`` behind HTTPS
without ``COOKIE_DOMAIN``, which a browser accepts only from the host itself,
and ``__Secure-`` with ``COOKIE_DOMAIN``, whose every host is then trusted
(:func:`serving.auth.cookies.gateway_cookie_scope`). Where another host can
still add a copy, a request that carries one of them more than once is not
chosen between: the callback claims no flow and expires every copy.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from serving import organizations
from serving.audit import AuditActor, AuditTarget
from serving.auth import oidc, sso_accounts
from serving.auth.browser_sessions import prepare_sign_in
from serving.auth.cookies import (
    cookie_stem,
    cookie_values,
    copies_to_act_on,
    expire_every_copy,
    gateway_cookie_scope,
    only_cookie,
)
from serving.auth.request_origin import require_console_origin
from serving.config import sso as sso_config
from serving.config.settings import get_settings, get_signup_notify_emails
from serving.schemas_auth import (
    SsoDiscoverRequest,
    SsoIdentitiesResponse,
    SsoLinkIdentityRequest,
    SsoMessageResponse,
    SsoPendingLinkResponse,
    SsoReauthStartRequest,
    SsoStartResponse,
    SsoUnlinkIdentityRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_current_user,
    get_db_logger,
    get_operational_store,
    user_audit_actor,
)
from serving.servers.routers.auth_routes import start_user_session
from serving.servers.routers.reauth import confirm_account_owner
from serving.setup_state import refresh_setup_state
from serving.storage import sso as sso_store
from serving.utils.email import is_email_enabled, send_new_registration_admin_email
from serving.utils.jwt import generate_ulid
from serving.utils.logging import get_logger
from serving.utils.request_ip import get_client_ip, get_client_ip_info
from serving.utils.sso_rate_limit import check_and_record_sso_start

if TYPE_CHECKING:
    from serving.config.sso import SsoProvider

# A POST here must come from the console (serving.auth.request_origin); the
# callback is a GET, a navigation from the provider.
router = APIRouter(
    prefix="/auth/sso", tags=["Authentication"], dependencies=[Depends(require_console_origin)]
)
logger = get_logger(__name__)

#: How long a redirect to a provider, and an identity waiting to be linked, stay good.
FLOW_LIFETIME = timedelta(minutes=10)
PENDING_LINK_LIFETIME = timedelta(minutes=10)

#: The path every cookie here is scoped to: only these routes ever read them.
_COOKIE_PATH = "/auth/sso"
_DEFAULT_RETURN = "/dashboard"
_LOGIN_PAGE = "/login"


# -- small helpers --------------------------------------------------------------


def _cookie_name(suffix: str) -> str:
    """A cookie of these routes: the session cookie's stem and *suffix*, with their prefix.

    ``__Host-``, ``__Secure-`` or none, as :func:`gateway_cookie_scope` finds
    the deployment allows, the same prefix the session cookie gets.
    """
    return f"{gateway_cookie_scope(_COOKIE_PATH).prefix}{cookie_stem()}_{suffix}"


def _flow_cookie(purpose: str) -> str:
    """The cookie that binds a flow of one purpose to the browser that started it.

    One for each purpose. A sign-in can be started by a plain link, from any
    site; with a cookie of its own it cannot replace the binding of a
    confirmation or a link the signed-in user is in the middle of.
    """
    return _cookie_name(f"sso_flow_{purpose}")


def _link_cookie() -> str:
    return _cookie_name("sso_link")


def _set_cookie(response: Response, name: str, value: str, lifetime: timedelta) -> None:
    scope = gateway_cookie_scope(_COOKIE_PATH)
    # Always Lax, whatever the site-wide setting: the provider sends the browser
    # back in a cross-site navigation, which a Strict cookie would not join.
    response.set_cookie(
        key=name,
        value=value,
        max_age=int(lifetime.total_seconds()),
        httponly=True,
        secure=scope.secure,
        samesite="lax",
        domain=scope.domain,
        path=scope.path,
    )


def _clear_cookie(response: Response, name: str) -> None:
    scope = gateway_cookie_scope(_COOKIE_PATH)
    response.delete_cookie(
        key=name,
        httponly=True,
        secure=scope.secure,
        samesite="lax",
        domain=scope.domain,
        path=scope.path,
    )


def _clear_every_copy(request: Request, response: Response, name: str) -> None:
    """Expire each copy of cookie *name* the request carried, wherever it was set."""
    scope = gateway_cookie_scope(_COOKIE_PATH)
    expire_every_copy(
        request, response, name, domain=scope.domain, secure=scope.secure, samesite="lax"
    )


def internal_path(raw: str | None, fallback: str = _DEFAULT_RETURN) -> str:
    """Return *raw* when it is a path inside the console, else *fallback*.

    The rule the console applies to ``?next=`` (``internalPathOr``): a path,
    with nothing a URL parser would rewrite into another origin. Browsers read
    a backslash as a slash and strip control characters before parsing, so
    both are refused outright rather than modelled.
    """
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return fallback
    if "\\" in raw or any(ord(char) <= 0x20 for char in raw):
        return fallback
    parts = urlsplit("https://sentinel.invalid" + raw)
    if parts.scheme != "https" or parts.netloc != "sentinel.invalid":
        return fallback
    return raw


def _with_param(path: str, name: str, value: str) -> str:
    base, _, fragment = path.partition("#")
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}{name}={quote(value, safe='')}" + (f"#{fragment}" if fragment else "")


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=302)


#: The machine-readable codes of the refusals an account's own SSO pages tell
#: apart, in ``error.type`` of the 409 body: the console reads the code, not
#: the sentence, which may change.
ORGANIZATION_IDENTITY = "organization_identity"
LAST_SIGN_IN_METHOD = "last_sign_in_method"
ORGANIZATION_CONNECTION = "organization_connection"

#: What a member is told when it links an identity its organization does not hold.
ORGANIZATION_CONNECTION_DETAIL = (
    "This account belongs to an organization. It connects only the single sign-on "
    "of its organization."
)


def _conflict(code: str, message: str) -> HTTPException:
    """A 409 that names its reason by *code* (``error.type``) beside the sentence."""
    return HTTPException(
        status_code=409, detail={"error": {"type": code, "message": message, "code": 409}}
    )


def _login_error(code: str) -> RedirectResponse:
    return _redirect(_with_param(_LOGIN_PAGE, "sso_error", code))


def _redirect_uri(provider: SsoProvider) -> str | None:
    """The callback address registered at the provider, or None when it cannot be built.

    From ``FRONTEND_URL``, the console's public address: the session cookies
    the callback sets must land on the console's own host, and a ``Host``
    header is not to be trusted with where a provider sends a signed-in user.
    """
    base = (get_settings().frontend_url or "").strip().rstrip("/")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{base}/auth/sso/{provider.id}/callback"


def _oidc_settings(provider: SsoProvider) -> oidc.OidcSettings | None:
    secret = sso_config.client_secret(provider)
    if not secret:
        return None
    return oidc.OidcSettings(
        issuer=provider.issuer,
        client_id=provider.client_id,
        client_secret=secret,
        client_auth_method=provider.client_auth_method,
        scopes=tuple(provider.scopes),
        required_claims=tuple(provider.required_claims.items()),
    )


class _Unavailable(Exception):
    """Single sign-on at a provider cannot be started; the reason is for the log."""


async def _start_flow(
    op_store: Any,
    response: Response,
    provider: SsoProvider,
    *,
    purpose: str,
    return_to: str,
    login_hint: str | None = None,
    user_id: str | None = None,
    sid: str | None = None,
    reauth_purpose: str | None = None,
) -> str:
    """Record a flow, bind it to this browser, and return the provider's sign-in URL."""
    redirect_uri = _redirect_uri(provider)
    settings = _oidc_settings(provider)
    if redirect_uri is None:
        raise _Unavailable("FRONTEND_URL is not an absolute URL")
    if settings is None:
        raise _Unavailable(f"the client secret of provider {provider.id} is not set")
    state = secrets.token_urlsafe(32)
    binding = secrets.token_urlsafe(32)
    try:
        url, protocol_state = await oidc.begin(
            settings,
            redirect_uri=redirect_uri,
            state=state,
            login_hint=login_hint,
            fresh_login=purpose == "reauth",
        )
    except oidc.SsoProtocolError as exc:
        raise _Unavailable(f"provider {provider.id}: {exc.reason}") from exc
    await op_store.create_sso_flow(
        state_hash=oidc.hash_value(state),
        binding_hash=oidc.hash_value(binding),
        provider_id=provider.id,
        purpose=purpose,
        return_to=return_to,
        protocol_state=protocol_state,
        expires_at=datetime.now(UTC) + FLOW_LIFETIME,
        user_id=user_id,
        sid=sid,
        reauth_purpose=reauth_purpose,
    )
    _set_cookie(response, _flow_cookie(purpose), binding, FLOW_LIFETIME)
    return url


async def _allow_start(request: Request, *, account: str | None = None) -> bool:
    return await check_and_record_sso_start(get_client_ip_info(request), account=account)


async def _record_login(
    op_store: Any,
    request: Request,
    *,
    provider: SsoProvider,
    email: str | None,
    outcome: str,
    failure_reason: str | None,
    user_id: str | None,
) -> None:
    """Best-effort write to ``login_events``; never breaks a sign-in on failure."""
    try:
        await op_store.record_login_event(
            email=email or f"sso:{provider.id}",
            outcome=outcome,
            failure_reason=failure_reason,
            user_id=user_id,
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except Exception:
        logger.exception(
            "login_event_write_failed (outcome=%s reason=%s)", outcome, failure_reason or "-"
        )


# -- starting a sign-in -----------------------------------------------------------


@router.post("/discover", response_model=SsoStartResponse)
async def sso_discover(
    request: Request,
    response: Response,
    body: SsoDiscoverRequest,
    op_store=Depends(get_operational_store),
) -> SsoStartResponse:
    """Find the provider that answers for an email's domain and start a sign-in there.

    The sign-in page's single sign-on entry. The email arrives in the body, so
    it reaches no access log, and no account is looked up: the answer is the
    same whether or not the address has an account here.

    Raises:
        HTTPException: 429 when this address started too many sign-ins; 503
            when the provider for the email cannot be reached or is not fully
            configured, or while first-run setup is pending.
    """
    # A first sign-in may create an account, and the first account must be the
    # administrator first-run setup creates: nothing starts before that.
    if await refresh_setup_state():
        raise HTTPException(status_code=503, detail="This deployment has not been set up yet.")
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not available")
    if not await _allow_start(request):
        raise HTTPException(
            status_code=429,
            detail="Too many sign-in attempts. Please try again later.",
            headers={"Retry-After": "3600"},
        )
    provider = sso_config.provider_for_email(body.email)
    if provider is None:
        return SsoStartResponse(available=False)
    try:
        url = await _start_flow(
            op_store,
            response,
            provider,
            purpose="login",
            return_to=internal_path(body.return_to),
            login_hint=str(body.email).lower(),
        )
    except _Unavailable as exc:
        logger.warning(f"Single sign-on unavailable: {exc}")
        raise HTTPException(
            status_code=503, detail="Single sign-on is unavailable right now."
        ) from None
    return SsoStartResponse(authorization_url=url)


@router.get("/{provider_id}/start")
async def sso_start(
    provider_id: str,
    request: Request,
    return_to: str | None = None,
    op_store=Depends(get_operational_store),
) -> RedirectResponse:
    """Go straight to one provider, without asking for an email first.

    A plain link: an organization can put it on its own portal, and the
    account chooser uses it for an account that signs in this way. It is not
    shown on the sign-in page. A provider that is not enabled, or cannot be
    reached, sends the browser to the sign-in page with an error code.
    """
    provider = sso_config.provider_by_id(provider_id)
    if provider is None or not op_store or await refresh_setup_state():
        return _login_error("unavailable")
    if not await _allow_start(request):
        return _login_error("rate_limited")
    redirect = _redirect("/")
    try:
        url = await _start_flow(
            op_store, redirect, provider, purpose="login", return_to=internal_path(return_to)
        )
    except _Unavailable as exc:
        logger.warning(f"Single sign-on unavailable: {exc}")
        return _login_error("unavailable")
    redirect.headers["location"] = url
    return redirect


# -- the provider's answer ---------------------------------------------------------


def _flow_error(flow: dict[str, Any], code: str) -> RedirectResponse:
    """End a claimed flow with an error code, back where it was started from."""
    if flow["purpose"] == "login":
        response = _login_error(code)
    else:
        # Started by a signed-in user from a console page: the sign-in page
        # would only send them on, and the code with it.
        response = _redirect(_with_param(flow["return_to"], "sso_error", code))
    _clear_cookie(response, _flow_cookie(flow["purpose"]))
    return response


@router.get("/{provider_id}/callback")
async def sso_callback(
    provider_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    op_store=Depends(get_operational_store),
    db_logger=Depends(get_db_logger),
) -> RedirectResponse:
    """Receive the browser back from the provider and finish what the flow started.

    Always answers with a redirect to a console page. The flow is claimed
    first, exactly once, and only by the browser that started it at this
    provider; then the code is exchanged and the identity validated; then the
    flow's purpose decides what the identity is used for. A request that
    carries a flow cookie more than once claims nothing.
    """
    if not op_store or await refresh_setup_state():
        return _login_error("unavailable")
    names = [_flow_cookie(purpose) for purpose in _PURPOSES]
    repeated = [name for name in names if len(cookie_values(request, name)) > 1]
    if repeated:
        # A copy another host set, beside or instead of the browser's own:
        # neither is chosen, no flow is claimed, and every copy is expired.
        response = _login_error("expired")
        for name in repeated:
            _clear_every_copy(request, response, name)
        return response
    bindings = [oidc.hash_value(value) for name in names if (value := only_cookie(request, name))]
    # One statement finds the flow, checks that this browser holds its cookie
    # and that this is the provider it was started at, and marks it used. A
    # request that fails any of these changes nothing: the flow stays good for
    # the browser that started it, and that browser's cookies are left alone.
    flow = (
        await op_store.consume_sso_flow(
            oidc.hash_value(state), provider_id=provider_id, binding_hashes=bindings
        )
        if state and bindings
        else None
    )
    if flow is None:
        return _login_error("expired")
    if error:
        # The provider's description of the error is not shown or logged in full.
        logger.info(f"Single sign-on at {provider_id} returned error {error[:64]!r}")
        return _flow_error(flow, "cancelled" if error == "access_denied" else "failed")
    provider = sso_config.provider_by_id(provider_id)
    redirect_uri = _redirect_uri(provider) if provider else None
    settings = _oidc_settings(provider) if provider else None
    if provider is None or redirect_uri is None or settings is None or not code:
        return _flow_error(flow, "unavailable" if code else "failed")
    try:
        identity = await oidc.complete(
            settings,
            redirect_uri=redirect_uri,
            code=code,
            protocol_state=flow["protocol_state"],
        )
    except oidc.SsoProtocolError as exc:
        logger.warning(f"Single sign-on at {provider.id} did not complete: {exc.reason}")
        return _flow_error(flow, exc.code)

    handler = _PURPOSES.get(flow["purpose"])
    if handler is None:
        return _flow_error(flow, "failed")
    response = await handler(
        request=request,
        background_tasks=background_tasks,
        op_store=op_store,
        db_logger=db_logger,
        provider=provider,
        flow=flow,
        identity=identity,
    )
    _clear_cookie(response, _flow_cookie(flow["purpose"]))
    return response


async def _finish_login(
    *,
    request: Request,
    background_tasks: BackgroundTasks,
    op_store: Any,
    db_logger: Any,
    provider: SsoProvider,
    flow: dict[str, Any],
    identity: oidc.ExternalIdentity,
) -> RedirectResponse:
    """Sign the identity in, hold it for linking, or refuse it."""
    resolution = await sso_accounts.resolve_sign_in(op_store, provider, identity)
    client_ip = get_client_ip(request)

    if resolution.created is not None:
        created = resolution.created
        await log_admin_action(
            db_logger,
            action="create_user",
            actor=AuditActor.anonymous(client_ip),
            target=AuditTarget.user(created["id"]),
            details={
                "email": created.get("email"),
                "user_name": created.get("user_name"),
                "status": created.get("status"),
                "requires_approval": created.get("status") == "pending_approval",
                "sso_provider": provider.id,
            },
        )
        if created.get("status") == "pending_approval" and is_email_enabled():
            notify = get_settings().signup_admin_notify_enabled
            try:
                from serving.config.runtime_settings import get_runtime_settings_instance

                notify = await get_runtime_settings_instance().get_bool(
                    "signup_admin_notify_enabled"
                )
            except (RuntimeError, KeyError):
                pass
            if notify:
                for notify_email in get_signup_notify_emails():
                    background_tasks.add_task(
                        send_new_registration_admin_email,
                        to_email=notify_email,
                        user_email=created.get("email") or "",
                        user_name=created.get("user_name"),
                        user_id=created["id"],
                        use_case=f"Single sign-on ({provider.display_name})",
                    )

    if resolution.joined_organization is not None:
        member = resolution.created or resolution.user or {}
        await organizations.log_join(
            db_logger,
            user_id=member["id"],
            organization_id=resolution.joined_organization,
            provider=provider,
            source_ip=client_ip,
        )

    if resolution.refused is not None:
        await _record_login(
            op_store,
            request,
            provider=provider,
            email=identity.email,
            outcome="failure",
            failure_reason=f"sso_{resolution.refused}",
            user_id=resolution.created["id"] if resolution.created else None,
        )
        return _login_error(sso_accounts.page_code(resolution.refused))

    if resolution.pending_link:
        token = secrets.token_urlsafe(32)
        await op_store.create_sso_pending_link(
            token_hash=oidc.hash_value(token),
            provider_id=provider.id,
            issuer=identity.issuer,
            subject=identity.subject,
            email=identity.email or "",
            expires_at=datetime.now(UTC) + PENDING_LINK_LIFETIME,
        )
        response = _redirect(_with_param(_LOGIN_PAGE, "sso", "link"))
        _set_cookie(response, _link_cookie(), token, PENDING_LINK_LIFETIME)
        return response

    user = resolution.user or {}
    try:
        browser = await prepare_sign_in(op_store, request, user["id"])
    except HTTPException:
        await _record_login(
            op_store,
            request,
            provider=provider,
            email=identity.email,
            outcome="failure",
            failure_reason="browser_account_limit",
            user_id=user["id"],
        )
        return _login_error("browser_full")

    target = _with_param(_LOGIN_PAGE, "sso", "complete")
    response = _redirect(_with_param(target, "next", flow["return_to"]))
    try:
        await start_user_session(
            op_store, response, browser, user, user_role=user.get("role") or "free", request=request
        )
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        # The browser's cookie was rotated after this request read it: the
        # sign-in added the account nowhere, and the page asks to start again.
        await _record_login(
            op_store,
            request,
            provider=provider,
            email=identity.email or user.get("email"),
            outcome="failure",
            failure_reason="browser_session_changed",
            user_id=user["id"],
        )
        return _login_error("expired")
    # Only once the account is signed in: a sign-in refused above is no
    # sign-in, and a success here makes its address a known one for the
    # administrator-activity alerts.
    await op_store.update_user_last_login(user["id"])
    if resolution.identity_id:
        await op_store.touch_user_identity(resolution.identity_id)
    await _record_login(
        op_store,
        request,
        provider=provider,
        email=identity.email or user.get("email"),
        outcome="success",
        failure_reason=None,
        user_id=user["id"],
    )
    logger.info(f"User signed in through single sign-on: {user['id']} ({provider.id})")
    return response


async def _finish_reauth(
    *,
    request: Request,
    background_tasks: BackgroundTasks,
    op_store: Any,
    db_logger: Any,
    provider: SsoProvider,
    flow: dict[str, Any],
    identity: oidc.ExternalIdentity,
) -> RedirectResponse:
    """Record that the account's owner just signed in again at their provider.

    The confirmation counts only when the identity is the one linked to the
    account that asked, and the provider says the sign-in happened during this
    flow: ``prompt=login`` is a request a provider may ignore, so the time it
    reports is what is checked.
    """
    linked = await op_store.get_user_identity(identity.issuer, identity.subject)
    if linked is None or linked["user_id"] != flow["user_id"]:
        # Someone else's identity, however valid, confirms nothing for this account.
        return _flow_error(flow, "failed")
    if not sso_accounts.serves(provider, linked):
        # As for a sign-in: only the provider the identity was linked through.
        return _flow_error(flow, "failed")
    account = await op_store.get_user_by_id(flow["user_id"]) or {}
    membership = await organizations.membership_of(op_store, flow["user_id"])
    if await organizations.refuses_connection(op_store, account, provider.id, membership):
        # As for a sign-in: a member confirms at its organization's provider only.
        return _flow_error(flow, ORGANIZATION_CONNECTION)
    earliest = flow["created_at"] - timedelta(seconds=oidc.CLOCK_SKEW_SECONDS)
    if identity.authenticated_at is None or identity.authenticated_at < earliest:
        return _flow_error(flow, "failed")
    await op_store.mark_sso_reauth_verified(flow["state_hash"])
    return _redirect(_with_param(flow["return_to"], "reauth", flow["reauth_purpose"] or ""))


async def _finish_link(
    *,
    request: Request,
    background_tasks: BackgroundTasks,
    op_store: Any,
    db_logger: Any,
    provider: SsoProvider,
    flow: dict[str, Any],
    identity: oidc.ExternalIdentity,
) -> RedirectResponse:
    """Link the identity to the signed-in account that asked for it in Settings.

    The account's own email need not be the identity's: its owner confirmed
    before the flow started, and has now signed in at the provider, so both
    sides are theirs. But it must be an email the provider answers for: an
    account outside the provider's domains gains nothing from its
    organization, and a sign-in through the organization would open a
    personal account. And an address that is already another account's is not
    linked here. One address belongs to one account, and that account is where
    its identity is connected.

    The session that asked must still be live. Its owner confirmed in that
    session; once they sign out, or the session is revoked, what it started
    no longer adds a way in.
    """
    sid = flow.get("sid")
    if not sid or not await op_store.session_is_live(flow["user_id"], sid):
        return _flow_error(flow, "expired")
    account = await op_store.get_user_by_id(flow["user_id"])
    if account is None or not organizations.may_link(provider, account.get("email")):
        # Checked when the flow started; the account's email may have changed since.
        return _flow_error(flow, "failed")
    membership = await organizations.membership_of(op_store, flow["user_id"])
    if await organizations.refuses_connection(op_store, account, provider.id, membership):
        # Checked when the flow started; the account may have joined since.
        return _flow_error(flow, ORGANIZATION_CONNECTION)
    unlinked = await op_store.get_user_identity(identity.issuer, identity.subject) is None
    if unlinked and identity.email:
        holder = await op_store.get_user_by_email(identity.email)
        if holder is not None and holder["id"] != flow["user_id"]:
            return _flow_error(flow, "email_in_use")
    outcome = await op_store.link_user_identity(
        identity_id=generate_ulid(),
        user_id=flow["user_id"],
        provider_id=provider.id,
        issuer=identity.issuer,
        subject=identity.subject,
        email=identity.email,
    )
    if outcome != sso_store.LINKED:
        codes = {
            sso_store.IDENTITY_IN_USE: "identity_in_use",
            sso_store.ISSUER_CONFLICT: "identity_conflict",
            sso_store.ACCOUNT_INACTIVE: "inactive",
        }
        return _flow_error(flow, codes.get(outcome, "failed"))
    client_ip = get_client_ip(request)
    await log_admin_action(
        db_logger,
        action="link_sso_identity",
        details={"sso_provider": provider.id, "email": identity.email},
        actor=AuditActor.user(flow["user_id"], client_ip),
        target=AuditTarget.user(flow["user_id"]),
    )
    joined = await organizations.joined_organization(op_store, flow["user_id"], membership)
    if joined is not None:
        await organizations.log_join(
            db_logger,
            user_id=flow["user_id"],
            organization_id=joined,
            provider=provider,
            source_ip=client_ip,
        )
    return _redirect(_with_param(flow["return_to"], "sso_linked", "1"))


#: What each flow purpose does with the identity the provider returned.
_PURPOSES = {"login": _finish_login, "reauth": _finish_reauth, "link": _finish_link}


# -- linking an identity to an account that already exists -----------------------


def _provider_name(provider_id: str) -> str:
    provider = sso_config.provider_by_id(provider_id)
    return provider.display_name if provider else provider_id


@router.get("/link", response_model=SsoPendingLinkResponse)
async def get_pending_link(
    request: Request,
    op_store=Depends(get_operational_store),
) -> SsoPendingLinkResponse:
    """Describe the identity this browser's last sign-in left waiting to be linked.

    Read from the browser's cookie, so the email never travels in a URL.

    Raises:
        HTTPException: 404 when nothing is waiting, or it expired, or the
            browser sent the cookie more than once.
    """
    token = only_cookie(request, _link_cookie())
    pending = (
        await op_store.get_sso_pending_link(oidc.hash_value(token)) if token and op_store else None
    )
    if pending is None:
        raise HTTPException(status_code=404, detail="No single sign-on is waiting to be linked.")
    # By the provider alone: nothing about the account is said before its
    # owner signs in.
    owner = await organizations.organization_of_provider(op_store, pending["provider_id"])
    return SsoPendingLinkResponse(
        provider_id=pending["provider_id"],
        provider_name=_provider_name(pending["provider_id"]),
        email=pending["email"],
        sso_only_after_link=owner is not None,
    )


@router.post("/link/confirm", response_model=SsoMessageResponse)
async def confirm_pending_link(
    request: Request,
    response: Response,
    current_user: dict[str, Any] = Depends(get_current_user),
    op_store=Depends(get_operational_store),
    db_logger=Depends(get_db_logger),
) -> SsoMessageResponse:
    """Link the waiting identity to the signed-in account, at its owner's request.

    The account must carry the email the identity was matched by: on a shared
    computer, someone signing in to their own account must not be able to
    accept an identity another person left waiting.

    Raises:
        HTTPException: 404 when nothing is waiting or it expired, or the
            browser sent the cookie more than once; 409 when the signed-in
            account has another email, already holds an identity from the
            same provider, or the identity was linked elsewhere meanwhile; 403
            when the account is not active.
    """
    token = only_cookie(request, _link_cookie())
    token_hash = oidc.hash_value(token) if token else None
    pending = await op_store.get_sso_pending_link(token_hash) if token_hash else None
    if pending is None:
        raise HTTPException(status_code=404, detail="No single sign-on is waiting to be linked.")
    if (current_user.get("email") or "").lower() != pending["email"].lower():
        raise HTTPException(
            status_code=409,
            detail="This single sign-on belongs to a different email address than the account "
            "you are signed in to.",
        )
    membership = await organizations.membership_of(op_store, current_user["user_id"])
    account = await op_store.get_user_by_id(current_user["user_id"]) or {}
    if await organizations.refuses_connection(
        op_store, account, pending["provider_id"], membership
    ):
        raise _conflict(ORGANIZATION_CONNECTION, ORGANIZATION_CONNECTION_DETAIL)
    if await op_store.consume_sso_pending_link(token_hash) is None:
        raise HTTPException(status_code=404, detail="No single sign-on is waiting to be linked.")
    _clear_cookie(response, _link_cookie())
    outcome = await op_store.link_user_identity(
        identity_id=generate_ulid(),
        user_id=current_user["user_id"],
        provider_id=pending["provider_id"],
        issuer=pending["issuer"],
        subject=pending["subject"],
        email=pending["email"],
    )
    _raise_unless_linked(outcome)
    await log_admin_action(
        db_logger,
        action="link_sso_identity",
        details={"sso_provider": pending["provider_id"], "email": pending["email"]},
        actor=user_audit_actor(request, current_user),
        target=AuditTarget.user(current_user["user_id"]),
    )
    joined = await organizations.joined_organization(op_store, current_user["user_id"], membership)
    provider = organizations.configured_provider(pending["provider_id"])
    if joined is not None and provider is not None:
        await organizations.log_join(
            db_logger,
            user_id=current_user["user_id"],
            organization_id=joined,
            provider=provider,
            source_ip=get_client_ip(request),
        )
    return SsoMessageResponse(message="Single sign-on connected.")


@router.post("/link/cancel", response_model=SsoMessageResponse)
async def cancel_pending_link(
    request: Request,
    response: Response,
    op_store=Depends(get_operational_store),
) -> SsoMessageResponse:
    """Drop the identity this browser left waiting; nothing is linked.

    Each copy of the cookie the browser sent is dropped and expired: one
    left behind, set by another host, would be what the browser has waiting.
    Only so many copies are looked up
    (:func:`~serving.auth.cookies.copies_to_act_on`); one beyond them is
    expired unread.
    """
    if op_store:
        for token in copies_to_act_on(request, _link_cookie()):
            if token:
                await op_store.delete_sso_pending_link(oidc.hash_value(token))
    if len(cookie_values(request, _link_cookie())) > 1:
        _clear_every_copy(request, response, _link_cookie())
    else:
        _clear_cookie(response, _link_cookie())
    return SsoMessageResponse(message="Single sign-on was not connected.")


def _raise_unless_linked(outcome: str) -> None:
    if outcome == sso_store.LINKED:
        return
    if outcome == sso_store.ACCOUNT_INACTIVE:
        raise HTTPException(status_code=403, detail="Account is not active.")
    if outcome == sso_store.OTHER_ORGANIZATION:
        raise HTTPException(
            status_code=409,
            detail="This account is a member of another organization.",
        )
    if outcome == sso_store.ISSUER_CONFLICT:
        raise HTTPException(
            status_code=409,
            detail="This account is already connected to a different identity from the same "
            "organization. Ask an administrator to remove it first.",
        )
    raise HTTPException(
        status_code=409,
        detail="This single sign-on is already connected to another account.",
    )


# -- confirming a sensitive action at the provider ---------------------------------


async def _start_for_account(
    op_store: Any,
    request: Request,
    response: Response,
    provider: SsoProvider,
    *,
    purpose: str,
    return_to: str,
    current_user: dict[str, Any],
    login_hint: str | None = None,
    reauth_purpose: str | None = None,
) -> SsoStartResponse:
    """Start a flow for the signed-in account; the answer tells the page where to go."""
    if not await _allow_start(request, account=current_user["user_id"]):
        raise HTTPException(
            status_code=429,
            detail="Too many sign-in attempts. Please try again later.",
            headers={"Retry-After": "3600"},
        )
    try:
        url = await _start_flow(
            op_store,
            response,
            provider,
            purpose=purpose,
            return_to=return_to,
            login_hint=login_hint,
            user_id=current_user["user_id"],
            sid=current_user.get("sid"),
            reauth_purpose=reauth_purpose,
        )
    except _Unavailable as exc:
        logger.warning(f"Single sign-on unavailable: {exc}")
        raise HTTPException(
            status_code=503, detail="Single sign-on is unavailable right now."
        ) from None
    return SsoStartResponse(authorization_url=url)


@router.post("/reauth/start", response_model=SsoStartResponse)
async def start_reauthentication(
    request: Request,
    response: Response,
    body: SsoReauthStartRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> SsoStartResponse:
    """Confirm a sensitive action by signing in again at the account's provider.

    For an account with no password and no verified phone. The provider is
    asked for a fresh sign-in; when the browser comes back, the confirmation
    is good for five minutes, once, for *purpose* and for this session, and
    the action's own endpoint is then called without a password.

    Raises:
        HTTPException: 409 when the account has no identity at a provider
            that is still offered; 429 and 503 as for starting a sign-in.
    """
    provider = await sso_accounts.account_provider(op_store, current_user["user_id"])
    if provider is None:
        raise HTTPException(
            status_code=409,
            detail="This account has no single sign-on to confirm with.",
        )
    return await _start_for_account(
        op_store,
        request,
        response,
        provider,
        purpose="reauth",
        return_to=internal_path(body.return_to, "/dashboard/settings"),
        current_user=current_user,
        login_hint=current_user.get("email"),
        reauth_purpose=body.purpose,
    )


# -- an account's own identities ----------------------------------------------------


async def _confirm_owner(
    request: Request,
    op_store: Any,
    current_user: dict[str, Any],
    *,
    password: str | None,
    purpose: str,
) -> None:
    """Ask the account's owner to confirm linking or unlinking a single sign-on.

    Its password, or a fresh sign-in at its provider when it has neither a
    password nor a phone. A phone code is not accepted for these two actions
    (its purposes are fixed in the schema), so an account whose only other
    proof is its phone sets a password first.
    """
    user_row = await op_store.get_user_by_id(current_user["user_id"])
    if not user_row:
        raise HTTPException(status_code=404, detail="User not found")
    # A member of an organization is not told to set a password, which it
    # cannot: the owner's confirmation sends it to its identity provider.
    if (
        not user_row.get("password_hash")
        and not sso_accounts.confirms_through_provider(user_row)
        and not await organizations.signs_in_through_sso_only(op_store, user_row)
    ):
        raise HTTPException(
            status_code=400,
            detail="Set a password before changing single sign-on.",
        )
    await confirm_account_owner(
        request,
        op_store,
        user_row,
        password=password,
        phone_code=None,
        purpose=purpose,
        sid=current_user.get("sid"),
    )


@router.get("/identities", response_model=SsoIdentitiesResponse)
async def list_identities(
    current_user: dict[str, Any] = Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> SsoIdentitiesResponse:
    """List the identities linked to the signed-in account.

    With the connection of an organization that this account could link, when
    the link would leave it with single sign-on only.
    """
    account = await op_store.get_user_by_id(current_user["user_id"]) or {}
    provider = await organizations.organization_provider_for(op_store, account.get("email"))
    # A platform administrator keeps its password, and a member has none to lose.
    if provider is not None and (
        organizations.is_platform_administrator(account)
        or await organizations.membership_of(op_store, current_user["user_id"]) is not None
    ):
        provider = None
    return SsoIdentitiesResponse(
        identities=await sso_accounts.identity_summaries(op_store, current_user["user_id"]),
        sso_only_provider=sso_accounts.provider_ref(provider),
    )


@router.post("/identities/link", response_model=SsoStartResponse)
async def link_identity(
    request: Request,
    response: Response,
    body: SsoLinkIdentityRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
    op_store=Depends(get_operational_store),
) -> SsoStartResponse:
    """Start linking an identity to the signed-in account, from Settings.

    Linking adds a way in to the account, so its owner confirms first, as for
    binding an email. The provider is found from the email's domain. Only an
    account with an email the provider answers for may link it; the callback
    also refuses an identity whose address is already another account's.

    Raises:
        HTTPException: 400 when the confirmation is wrong or missing, or the
            account must set a password first; 409 when the account's email is
            outside the provider's domains; 429 and 503 as for starting a
            sign-in.
    """
    # Before the confirmation: with no provider there is nothing to confirm,
    # and a confirmation made at a provider is good only once.
    provider = sso_config.provider_for_email(body.email)
    if provider is None:
        return SsoStartResponse(available=False)
    if not organizations.may_link(provider, current_user.get("email")):
        raise HTTPException(
            status_code=409,
            detail="Only an account with an email of this organization can connect its "
            "single sign-on.",
        )
    account = await op_store.get_user_by_id(current_user["user_id"]) or {}
    membership = await organizations.membership_of(op_store, current_user["user_id"])
    if await organizations.refuses_connection(op_store, account, provider.id, membership):
        raise _conflict(ORGANIZATION_CONNECTION, ORGANIZATION_CONNECTION_DETAIL)
    await _confirm_owner(
        request, op_store, current_user, password=body.password, purpose="link_sso"
    )
    return await _start_for_account(
        op_store,
        request,
        response,
        provider,
        purpose="link",
        return_to=internal_path(body.return_to, "/dashboard/settings"),
        current_user=current_user,
        login_hint=str(body.email).lower(),
    )


@router.post("/identities/{identity_id}/unlink", response_model=SsoMessageResponse)
async def unlink_identity(
    identity_id: str,
    request: Request,
    body: SsoUnlinkIdentityRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
    op_store=Depends(get_operational_store),
    db_logger=Depends(get_db_logger),
) -> SsoMessageResponse:
    """Remove one of the signed-in account's identities, confirmed by its owner.

    Raises:
        HTTPException: 400 when the confirmation is wrong or missing; 404 when
            the account holds no such identity; 409 when it is the account's
            only way to sign in, or the identity a member has from its own
            organization.
    """
    if await organizations.is_organization_identity(op_store, current_user["user_id"], identity_id):
        # Before the confirmation, which is good only once.
        raise _conflict(
            ORGANIZATION_IDENTITY,
            "This single sign-on belongs to your organization and cannot be disconnected.",
        )
    await _confirm_owner(
        request, op_store, current_user, password=body.password, purpose="unlink_sso"
    )
    outcome = await op_store.unlink_user_identity(
        identity_id=identity_id, user_id=current_user["user_id"], keep_last_sign_in=True
    )
    if outcome == sso_store.NOT_FOUND:
        raise HTTPException(status_code=404, detail="No such single sign-on on this account.")
    if outcome == sso_store.LAST_SIGN_IN:
        raise _conflict(
            LAST_SIGN_IN_METHOD,
            "This is the only way to sign in to this account. Set a password before "
            "disconnecting it.",
        )
    await log_admin_action(
        db_logger,
        action="unlink_sso_identity",
        details={"identity_id": identity_id},
        actor=user_audit_actor(request, current_user),
        target=AuditTarget.user(current_user["user_id"]),
    )
    return SsoMessageResponse(message="Single sign-on disconnected.")
