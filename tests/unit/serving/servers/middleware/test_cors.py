"""CORS never answers an unlisted origin with credentials.

``Settings`` refuses an entry of ``CORS_ALLOWED_ORIGINS`` that admits every site
(``*`` or ``null``). Should one reach the live settings all the same,
``SettingsCORSMiddleware`` drops it while credentials are allowed, so another
site still cannot read what a signed-in browser is sent.
"""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from serving.config.settings import get_settings
from serving.servers.app import CORS_OPTIONS
from serving.servers.middleware.cors import SettingsCORSMiddleware

CONSOLE = "https://console.example"
OTHER_SITE = "https://other-site.example"


def _app(**options: object) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SettingsCORSMiddleware, **options)

    @app.post("/auth/refresh")
    async def refresh() -> dict[str, str]:
        return {"access_token": "for-the-signed-in-browser"}

    return app


def _readable_with_credentials(response: Response, origin: str) -> bool:
    """Whether a browser lets a page on *origin* read *response*, cookies sent."""
    return (
        response.headers.get("access-control-allow-origin") == origin
        and response.headers.get("access-control-allow-credentials") == "true"
    )


async def _ask(app: FastAPI, origin: str) -> tuple[Response, Response]:
    """The preflight and the request a page on *origin* sends."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        preflight = await client.options(
            "/auth/refresh",
            headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
        )
        answer = await client.post("/auth/refresh", headers={"Origin": origin})
    return preflight, answer


@pytest.fixture
def live_origins(monkeypatch):
    """Put *origins* in the live settings as they are, past ``Settings`` validation."""
    get_settings.cache_clear()

    def put(origins: list[str]) -> None:
        monkeypatch.setattr(get_settings(), "cors_allowed_origins", origins)

    yield put
    get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origins",
    [["*", CONSOLE], [CONSOLE, "null"], [" * ", "NULL", CONSOLE]],
    ids=["star", "null", "spelled-otherwise"],
)
async def test_an_entry_that_admits_every_site_is_dropped(live_origins, caplog, origins) -> None:
    live_origins(origins)
    caplog.set_level(logging.WARNING, logger="serving.servers.middleware.cors")
    app = _app(**CORS_OPTIONS)

    for origin in (OTHER_SITE, "null"):
        preflight, answer = await _ask(app, origin)
        assert preflight.status_code == 400, origin
        assert "access-control-allow-origin" not in preflight.headers, origin
        assert not _readable_with_credentials(answer, origin), origin
    # The origins listed one by one keep working.
    preflight, answer = await _ask(app, CONSOLE)
    assert preflight.status_code == 200
    assert _readable_with_credentials(answer, CONSOLE)

    # Said once for each entry dropped, not on every request.
    dropped = [record for record in caplog.records if "Ignoring CORS_ALLOWED_ORIGINS" in record.msg]
    assert len(dropped) == len(origins) - 1
    assert all("admits every site" in record.getMessage() for record in dropped)


@pytest.mark.asyncio
async def test_an_unlisted_origin_is_never_answered_with_credentials(live_origins) -> None:
    live_origins([CONSOLE])
    app = _app(**CORS_OPTIONS)

    for origin in (OTHER_SITE, "null", f"{CONSOLE}.other-site.example"):
        preflight, answer = await _ask(app, origin)
        assert "access-control-allow-origin" not in preflight.headers, origin
        assert "access-control-allow-origin" not in answer.headers, origin


@pytest.mark.asyncio
async def test_without_credentials_every_origin_may_be_allowed(live_origins) -> None:
    """Only credentials make '*' dangerous; without them Starlette answers '*' as it is."""
    live_origins(["*"])
    app = _app(allow_methods=["*"])

    _preflight, answer = await _ask(app, OTHER_SITE)

    assert answer.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in answer.headers
