"""Wrong internal tokens count against their source, and a blocked source is refused.

``GATEWAY_GRANT_DISPATCH_TOKEN`` (``require_dispatch_token``) and
``OPENINFRA_INGEST_TOKEN`` (``require_ingest_token``) are shared strings with no
account to lock. A missing or wrong one counts in the auth-failure blocklist, as
a wrong API key is counted, and a blocked source is answered 429 in the error
envelope before the token is compared, even when it is the right one. A
deployment that has not set a token still answers 404 and counts nothing.
"""

from __future__ import annotations

import json
import logging

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from serving.config.settings import settings
from serving.openinfra import config as openinfra_config
from serving.servers.routers import internal_auth, openinfra
from serving.utils.auth_failure_blocklist import is_ip_blocked

DISPATCH = "dispatch-token-for-the-throttle-tests-0123456789"
INGEST = "ingest-token-for-the-throttle-tests-0123456789"
WRONG = "not-the-token-but-every-bit-as-long-0123456789"
SOURCE = "11.0.0.21"
OTHER_SOURCE = "11.0.0.22"
THRESHOLD = 3

CHECKS = {
    "dispatch": (internal_auth.ENV_DISPATCH_TOKEN, DISPATCH, "/dispatch-probe"),
    "ingest": (openinfra_config.INGEST_TOKEN, INGEST, "/ingest-probe"),
}


@pytest.fixture(autouse=True)
def small_limits(monkeypatch):
    """A block after three failures, for resolved and unresolved sources alike."""
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    for prefix in ("", "unresolved_"):
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_threshold", THRESHOLD)
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_window_sec", 100)
        monkeypatch.setattr(settings, f"{prefix}auth_failure_block_duration_sec", 1000)


@pytest.fixture
def app(monkeypatch) -> FastAPI:
    monkeypatch.setenv(internal_auth.ENV_DISPATCH_TOKEN, DISPATCH)
    monkeypatch.setenv(openinfra_config.INGEST_TOKEN, INGEST)
    app = FastAPI()

    @app.get("/dispatch-probe", dependencies=[Depends(internal_auth.require_dispatch_token)])
    async def dispatch_probe() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/ingest-probe", dependencies=[Depends(openinfra.require_ingest_token)])
    async def ingest_probe() -> dict[str, bool]:
        return {"ok": True}

    return app


def _client(app: FastAPI, source: str = SOURCE) -> AsyncClient:
    transport = ASGITransport(app=app, client=(source, 50000))
    return AsyncClient(transport=transport, base_url="http://gateway")


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
async def test_the_right_token_passes_and_counts_nothing(app, check):
    _setting, token, path = CHECKS[check]
    async with _client(app) as client:
        for _ in range(THRESHOLD + 1):
            response = await client.get(path, headers=_bearer(token))
            assert response.status_code == 200

    assert await is_ip_blocked(SOURCE) == (False, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
async def test_wrong_or_missing_tokens_block_their_source_even_for_the_right_one(
    app, check, caplog
):
    setting, token, path = CHECKS[check]
    caplog.set_level(logging.WARNING)
    async with _client(app) as client:
        attempts = [_bearer(WRONG), {}, _bearer(WRONG)]
        for headers in attempts:
            response = await client.get(path, headers=headers)
            assert response.status_code == 401
            assert response.json()["detail"]["error"]["type"] == "unauthorized"

        refused = await client.get(path, headers=_bearer(token))

    assert refused.status_code == 429
    assert refused.json() == {
        "detail": {
            "error": {
                "type": "rate_limited",
                "message": "Too many authentication failures from this IP. Temporarily blocked.",
            }
        }
    }
    assert 1 <= int(refused.headers["Retry-After"]) <= 1000
    logged = [record for record in caplog.records if record.getMessage() == "shared_secret_refused"]
    assert len(logged) == len(attempts)
    assert {record.setting for record in logged} == {setting}
    assert {record.remote_ip for record in logged} == {SOURCE}
    for record in logged:
        assert WRONG not in json.dumps(record.__dict__, default=str)


@pytest.mark.asyncio
async def test_failures_at_either_token_add_up_and_hold_only_their_source(app):
    async with _client(app) as client:
        await client.get("/dispatch-probe", headers=_bearer(WRONG))
        await client.get("/ingest-probe", headers=_bearer(WRONG))
        await client.get("/dispatch-probe", headers=_bearer(WRONG))
        blocked = await client.get("/ingest-probe", headers=_bearer(INGEST))
    async with _client(app, OTHER_SOURCE) as client:
        elsewhere = await client.get("/dispatch-probe", headers=_bearer(DISPATCH))

    assert blocked.status_code == 429
    assert elsewhere.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("check", CHECKS)
async def test_an_unconfigured_token_answers_404_and_counts_nothing(app, check, monkeypatch):
    setting, _token, path = CHECKS[check]
    monkeypatch.setenv(setting, "")
    async with _client(app) as client:
        for _ in range(THRESHOLD + 1):
            response = await client.get(path, headers=_bearer(WRONG))
            assert response.status_code == 404

    assert await is_ip_blocked(SOURCE) == (False, 0)
