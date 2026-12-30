"""Batch downloads outlive the request timeout (M26).

``TimeoutMiddleware`` ends a response at ``REQUEST_TIMEOUT_SECONDS`` even after
its ``200`` went out, unless the response is a stream. A JSONL download of a
large batch is one: every download route marks itself so, and gets the stream
cap instead. Here the request timeout is a second and the stores serve a page
every 0.25 s, so an unmarked download (1.5 s) would end short. A response starts
in about 20 ms; the second also covers a CI runner that stalls for a fraction
of one before the first byte, which a 0.25 s timeout answered with a 504.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import FastAPI, Header
from httpx import ASGITransport, AsyncClient

from serving.batch import config as batch_config_module, delivery as batch_delivery
from serving.servers.auth import verify_batch_management_identity
from serving.servers.deps import AppServices, get_current_user
from serving.servers.middleware.timeout import TimeoutMiddleware
from serving.servers.routers import batch_console, batch_console_create, batches, files
from tests.fixtures import batch_downloads
from tests.fixtures.batch_downloads import (
    OWNER,
    PAGES,
    SlowBatchStore,
    SlowFileStore,
)

REQUEST_TIMEOUT = 1.0
PAGE_DELAY = 0.25


@pytest.fixture
def app(monkeypatch) -> TimeoutMiddleware:
    monkeypatch.setattr(batch_config_module, "config_value", lambda key, default=None: default)
    monkeypatch.setattr(batch_downloads, "PAGE_DELAY", PAGE_DELAY)
    # Allow all five download paths to stream concurrently under the single test owner.
    monkeypatch.setattr(batch_delivery, "MAX_DOWNLOADS_PER_OWNER", len(DOWNLOAD_PATHS))
    application = FastAPI()
    application.state.services = AppServices(
        router=None, batch_store=SlowBatchStore(), batch_file_store=SlowFileStore()
    )

    async def identity(authorization: str | None = Header(None)) -> dict[str, Any]:
        return {"authenticated": True, "user_id": OWNER, "role": "internal"}

    application.dependency_overrides[verify_batch_management_identity] = identity
    application.dependency_overrides[get_current_user] = identity
    for module in (batches, files, batch_console, batch_console_create):
        application.include_router(module.router)
    return TimeoutMiddleware(application, timeout_s=REQUEST_TIMEOUT, stream_timeout_s=30)


DOWNLOAD_PATHS = (
    ("/v1/batches/batch_1/output.jsonl", PAGES),
    ("/v1/files/file-1/content", PAGES),
    ("/user/batches/batch_1/results", PAGES),
    ("/user/batches/batch_1/requests", PAGES),
    ("/user/batch-files/file-1/content", PAGES),
)


@pytest.mark.asyncio
async def test_a_download_slower_than_the_request_timeout_is_served_whole(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(
            *(
                client.get(path, headers={"Authorization": "Bearer k"})
                for path, _lines in DOWNLOAD_PATHS
            )
        )

    for (path, lines), response in zip(DOWNLOAD_PATHS, responses, strict=True):
        assert response.status_code == 200, path
        assert response.content.count(b"\n") == lines, path
