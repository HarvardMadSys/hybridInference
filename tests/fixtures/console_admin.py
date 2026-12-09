"""An administrator signed in to the console, for admin routes that confirm a change.

``ADMIN_TOKEN`` has no account and cannot confirm (``confirm_administrator``), so
a route that asks for confirmation is tested with a console session instead:
:func:`sign_in_console_admin` replaces ``verify_admin_access`` on an app with a
session of ``u-admin`` (``sid-1``) whose account has a password and no
authenticator, so the password confirms.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from fastapi import Request  # noqa: TC002 -- FastAPI reads the override's annotation at runtime

from serving import organizations
from serving.audit import AuditActor
from serving.config.settings import settings
from serving.servers.deps import verify_admin_access
from serving.servers.routers.admin import reauthentication
from serving.utils import password as password_utils
from serving.utils.login_rate_limit import reset_login_rate_limit_state

if TYPE_CHECKING:
    import pytest
    from fastapi import FastAPI

#: The signed-in administrator's password.
PASSWORD = "correct horse battery staple"
ADMIN_USER_ID = "u-admin"


def sign_in_console_admin(app: FastAPI, op_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit every admin request on *app* as ``u-admin``, confirmed by :data:`PASSWORD`.

    *op_store* answers ``get_user_by_id`` with the account. The sign-in rate
    limits are reset, so a wrong password in one test does not lock out the next.
    """

    async def console_session(request: Request) -> str:
        request.state.admin_user_id = ADMIN_USER_ID
        request.state.admin_session_id = "sid-1"
        request.state.audit_actor = AuditActor.admin(ADMIN_USER_ID, "127.0.0.1")
        return "admin@example.com"

    app.dependency_overrides[verify_admin_access] = console_session
    op_store.get_user_by_id = AsyncMock(
        return_value={
            "id": ADMIN_USER_ID,
            "email": "admin@example.com",
            "password_hash": "stored-hash",
            "phone": None,
            "phone_verified": False,
            "role": "admin",
            "status": "active",
        }
    )
    monkeypatch.setattr(password_utils, "verify_password", lambda plain, _hash: plain == PASSWORD)
    # No authenticator on the account, and no organization that signs it in
    # only through its identity provider: the password confirms.
    monkeypatch.setattr(reauthentication, "confirmed_by_two_factor", AsyncMock(return_value=False))
    monkeypatch.setattr(organizations, "signs_in_through_sso_only", AsyncMock(return_value=False))
    for name, value in (
        ("login_rate_limit_per_15min", 50),
        ("login_account_rate_limit_per_15min", 50),
        ("login_rate_limit_per_hour_per_ip", 50),
    ):
        monkeypatch.setattr(settings, name, value)
    reset_login_rate_limit_state()
