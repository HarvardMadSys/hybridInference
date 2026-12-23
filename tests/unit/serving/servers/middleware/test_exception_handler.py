"""Unit tests for exception handlers."""

from datetime import datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.exceptions import (
    AccountSuspendedError,
    AdminConfirmationRequiredError,
    TwoFactorRequiredError,
    UserNotFoundError,
)
from serving.servers.middleware.exception_handler import install_exception_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status", "code", "message"),
    [
        (UserNotFoundError("u-42 at db-internal:5432"), 404, "USER_NOT_FOUND", "User not found"),
        (AccountSuspendedError("suspended"), 403, "ACCOUNT_SUSPENDED", "Account is suspended"),
        (
            TwoFactorRequiredError("stale"),
            403,
            "TWO_FACTOR_REQUIRED",
            "This needs a code from your authenticator app.",
        ),
        (
            AdminConfirmationRequiredError("Deleting the account"),
            403,
            "ADMIN_CONFIRMATION_REQUIRED",
            "Deleting the account needs your confirmation: your password, or the code or single "
            "sign-on your account confirms with.",
        ),
    ],
)
async def test_a_domain_error_answers_with_its_code_never_its_text(error, status, code, message):
    """The raised text may name a user or a host; the client gets the code and a fixed sentence."""
    app = FastAPI()

    @app.get("/raise")
    def raise_it():
        raise error

    install_exception_handlers(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/raise")

    body = response.json()
    assert response.status_code == status
    assert (body["error_code"], body["message"]) == (code, message)
    assert datetime.fromisoformat(body["timestamp"])
    assert "u-42" not in response.text and "db-internal" not in response.text
