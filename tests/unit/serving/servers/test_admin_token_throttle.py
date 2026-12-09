"""Wrong admin tokens count against their source, and a blocked source is refused.

``ADMIN_TOKEN`` is one string with no account to lock, so ``verify_admin_access``
counts a wrong one in the auth-failure blocklist, as a wrong API key is counted,
and asks the blocklist before it compares: a blocked source is answered 429
even with the right token. A console session is checked first, so it is never
counted and never refused for its address.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from serving.config.settings import get_settings, settings
from serving.servers import deps
from serving.utils.auth_failure_blocklist import is_ip_blocked
from serving.utils.jwt import create_access_token

ADMIN_TOKEN = "admin-token-for-the-throttle-tests-0123456789"
WRONG = "not-the-admin-token-but-just-as-long-0123456789"
SOURCE = "11.0.0.21"
OTHER_SOURCE = "11.0.0.22"
THRESHOLD = 3


@pytest.fixture
def small_limits(monkeypatch):
    """A block after three failures, for resolved and unresolved sources alike."""
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    for prefix in ("", "unresolved_"):
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_threshold", THRESHOLD)
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_window_sec", 100)
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_duration_sec", 1000)


@pytest.fixture
def admin_app(monkeypatch, small_limits) -> FastAPI:
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_TOKEN)
    # Tried as a JWT first, which needs a signing secret to fail cleanly.
    monkeypatch.setenv("JWT_SECRET_KEY", "unit-test-jwt-secret-of-adequate-length")
    get_settings.cache_clear()
    app = FastAPI()

    @app.get("/admin-probe")
    async def probe(who: str = Depends(deps.verify_admin_access)) -> dict[str, str]:
        return {"who": who}

    app.dependency_overrides[deps.get_operational_store] = lambda: None
    return app


def _client(app: FastAPI, source: str = SOURCE) -> AsyncClient:
    transport = ASGITransport(app=app, client=(source, 50000))
    return AsyncClient(transport=transport, base_url="http://gateway")


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_the_right_token_is_admitted_and_counts_nothing(admin_app):
    async with _client(admin_app) as client:
        for _ in range(THRESHOLD + 1):
            response = await client.get("/admin-probe", headers=_bearer(ADMIN_TOKEN))
            assert response.status_code == 200

    assert await is_ip_blocked(SOURCE) == (False, 0)


@pytest.mark.asyncio
async def test_wrong_tokens_block_their_source_even_for_the_right_one(admin_app, caplog):
    caplog.set_level(logging.WARNING)
    async with _client(admin_app) as client:
        for _ in range(THRESHOLD):
            response = await client.get("/admin-probe", headers=_bearer(WRONG))
            assert response.status_code == 401
            assert response.json() == {"detail": "Invalid authentication token."}

        refused = await client.get("/admin-probe", headers=_bearer(ADMIN_TOKEN))

    assert refused.status_code == 429
    assert refused.json()["detail"] == (
        "Too many authentication failures from this IP. Temporarily blocked."
    )
    assert 1 <= int(refused.headers["Retry-After"]) <= 1000
    logged = [record for record in caplog.records if record.getMessage() == "shared_secret_refused"]
    assert len(logged) == THRESHOLD
    assert {record.setting for record in logged} == {"ADMIN_TOKEN"}
    assert {record.remote_ip for record in logged} == {SOURCE}
    for record in logged:
        assert WRONG not in json.dumps(record.__dict__, default=str)


@pytest.mark.asyncio
async def test_a_block_holds_only_its_own_source(admin_app):
    async with _client(admin_app) as client:
        for _ in range(THRESHOLD):
            await client.get("/admin-probe", headers=_bearer(WRONG))
    async with _client(admin_app, OTHER_SOURCE) as client:
        response = await client.get("/admin-probe", headers=_bearer(ADMIN_TOKEN))

    assert response.status_code == 200
    assert (await is_ip_blocked(SOURCE))[0] is True


@pytest.mark.asyncio
async def test_a_console_session_is_neither_counted_nor_refused_for_its_address(
    admin_app, monkeypatch
):
    expired, _jti = create_access_token(
        "u-admin", "admin@example.com", expires_delta=timedelta(minutes=-5), is_admin=True
    )
    async with _client(admin_app) as client:
        # An expired session is the gateway's own token run out, not a guess.
        for _ in range(THRESHOLD + 1):
            response = await client.get("/admin-probe", headers=_bearer(expired))
            assert response.status_code == 401
    assert await is_ip_blocked(SOURCE) == (False, 0)

    admitted: list[str] = []

    async def admit(_request, _op_store, payload):
        admitted.append(payload["sub"])
        return "admin@example.com"

    monkeypatch.setattr(deps, "admit_admin_session", admit)
    live, _jti = create_access_token("u-admin", "admin@example.com", is_admin=True)
    async with _client(admin_app) as client:
        for _ in range(THRESHOLD):
            await client.get("/admin-probe", headers=_bearer(WRONG))
        assert (await is_ip_blocked(SOURCE))[0] is True
        # A live session is admitted before the blocklist is asked.
        response = await client.get("/admin-probe", headers=_bearer(live))

    assert response.status_code == 200
    assert admitted == ["u-admin"]


@pytest.mark.asyncio
async def test_nothing_is_counted_while_the_admin_token_is_off(admin_app, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "")
    get_settings.cache_clear()
    async with _client(admin_app) as client:
        for _ in range(THRESHOLD + 1):
            response = await client.get("/admin-probe", headers=_bearer(WRONG))
            assert response.status_code == 401

    assert await is_ip_blocked(SOURCE) == (False, 0)
