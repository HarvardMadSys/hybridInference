"""Batch downloads are refused, not queued, when the process has no slot free (M27).

A download holding a slot is ended once its client reads nothing of it for a
while, or reads it more slowly than a minimum rate: a client that stopped
reading, or that takes only a little now and then, would otherwise keep the
slot until the stream cap, an hour by default.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from fastapi import FastAPI, Header
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from serving.batch import config as batch_config_module, delivery
from serving.servers.auth import verify_batch_management_identity
from serving.servers.deps import AppServices, get_current_user
from serving.servers.routers import batch_console, batch_console_create, batches, files
from serving.servers.streaming_response import SEND_PART_BYTES
from tests.fixtures.batch_downloads import OWNER, SlowBatchStore, SlowFileStore

RENDERED = [
    "/v1/batches/batch_1/output.jsonl",
    "/user/batches/batch_1/results",
    "/user/batches/batch_1/requests",
]
UPLOADS = ["/v1/files/file-1/content", "/user/batch-files/file-1/content"]


class _OutputFiles(SlowFileStore):
    """A result file of a sealed batch, rendered from its rows."""

    async def get_file(self, file_id: str, **_kwargs: Any) -> dict[str, Any]:
        row = await super().get_file(file_id)
        if file_id == "file-output":
            return {**row, "kind": "output", "batch_id": "batch_1", "bytes": 0, "sha256": None}
        return row


@pytest.fixture
def app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(batch_config_module, "config_value", lambda key, default=None: default)
    monkeypatch.setattr(delivery, "_downloads", delivery.Counter())
    monkeypatch.setattr(delivery, "_upload_downloads", delivery.Counter())
    monkeypatch.setattr(delivery, "MAX_DOWNLOADS_PER_OWNER", 1)
    monkeypatch.setattr(delivery, "MAX_UPLOAD_DOWNLOADS_PER_OWNER", 2)
    application = FastAPI()
    application.state.services = AppServices(
        router=None, batch_store=SlowBatchStore(), batch_file_store=_OutputFiles()
    )

    async def identity(authorization: str | None = Header(None)) -> dict[str, Any]:
        return {"authenticated": True, "user_id": OWNER, "role": "internal"}

    application.dependency_overrides[verify_batch_management_identity] = identity
    application.dependency_overrides[get_current_user] = identity
    for module in (batches, files, batch_console, batch_console_create):
        application.include_router(module.router)
    return application


async def _never(lines: int = 0):
    for _n in range(lines):
        yield b"x\n"


@pytest.mark.asyncio
async def test_a_download_past_the_owners_slots_is_a_429_with_retry_after(app):
    store = app.state.services.batch_store
    leases: list[dict[str, Any]] = []
    take_read_lease = store.take_read_lease

    async def counted(**kwargs: Any) -> str:
        leases.append(kwargs)
        return await take_read_lease(**kwargs)

    store.take_read_lease = counted
    held = delivery.hold_download(_never(), OWNER)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in [*RENDERED, "/v1/files/file-output/content"]:
            refused = await client.get(path, headers={"Authorization": "Bearer k"})
            assert refused.status_code == 429, path
            assert refused.headers["retry-after"] == str(delivery.DOWNLOAD_RETRY_AFTER_SECONDS)
            assert "Too many batch downloads" in refused.json()["detail"]
        # A refused download read nothing: it took no read lease.
        assert leases == []
        # An upload is sent as stored, not rendered: it takes none of these slots.
        upload = await client.get("/v1/files/file-1/content", headers={"Authorization": "Bearer k"})
        assert upload.status_code == 200

        await held.aclose()
        for path in RENDERED:
            served = await client.get(path, headers={"Authorization": "Bearer k"})
            assert served.status_code == 200, path
    # Downloads that ran took their leases where the refused ones were counted.
    assert len([lease for lease in leases if lease.get("batch_id")]) == len(RENDERED)
    # Every download gave its slot back as its response ended.
    assert dict(delivery._downloads) == {}


@pytest.mark.asyncio
async def test_downloads_of_uploads_have_slots_of_their_own(app):
    """Each stalled reader of an upload held four chunks, and nothing limited how many."""
    held = [delivery.hold_download(_never(), OWNER, upload=True) for _ in range(2)]
    headers = {"Authorization": "Bearer k"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for path in UPLOADS:
            refused = await client.get(path, headers=headers)
            assert refused.status_code == 429, path
            assert refused.headers["retry-after"] == str(delivery.DOWNLOAD_RETRY_AFTER_SECONDS)
        # Results have theirs.
        assert (await client.get(RENDERED[0], headers=headers)).status_code == 200

        # With one free, the API and the console both serve.
        await held[0].aclose()
        for path in UPLOADS:
            served = await client.get(path, headers=headers)
            assert served.status_code == 200, path
            assert len(served.content) == int(served.headers["content-length"])
        await held[1].aclose()
    assert dict(delivery._upload_downloads) == {}


@pytest.mark.parametrize("path", UPLOADS)
@pytest.mark.asyncio
async def test_a_client_that_stops_reading_an_upload_ends_its_download(
    app, monkeypatch, caplog, path
):
    monkeypatch.setattr(files, "DOWNLOAD_SEND_TIMEOUT_SECONDS", 0.05)
    scope = {
        **_scope(),
        "http_version": "1.1",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "server": ("test", 80),
        "client": ("127.0.0.1", 1),
        "headers": [(b"authorization", b"Bearer k")],
    }

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            await asyncio.Event().wait()

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(app(scope, _connected, send), timeout=5)

    events = [getattr(record, "event", None) for record in caplog.records]
    assert events.count("stream_send_timeout") == 1
    assert dict(delivery._upload_downloads) == {}


@pytest.mark.parametrize("surface", ["/v1/files", "/v1/batches"])
@pytest.mark.asyncio
async def test_both_surfaces_refuse_on_behalf_of_without_the_identity_dependency(app, surface):
    """The app here replaces the identity dependency, which refuses the header too."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.get(surface, headers={"X-On-Behalf-Of": "bob"})
    assert refused.status_code == 400
    assert f"not supported on {surface}:" in refused.json()["detail"]


def _scope() -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"spec_version": "2.3"},
        "method": "GET",
        "path": "/v1/files/file-output/content",
        "headers": [],
        "query_string": b"",
    }


async def _connected() -> dict[str, Any]:
    """An ASGI ``receive`` whose client never goes away."""
    await asyncio.Event().wait()
    return {"type": "http.disconnect"}


@pytest.mark.parametrize(
    ("floor", "grace", "ended"),
    [
        (32 * 1024 * 1024, 0.05, True),
        (320 * 1024, 0.05, False),
        (32 * 1024 * 1024, 5.0, False),
    ],
    ids=["floor-above-the-client", "floor-below-the-client", "grace-longer-than-the-download"],
)
@pytest.mark.asyncio
async def test_a_client_reading_below_the_minimum_rate_ends_its_download_and_frees_its_slot(
    monkeypatch, caplog, floor, grace, ended
):
    """The same client, taking a 64 KiB part every 20 ms (about 3 MiB/s), under three settings."""
    monkeypatch.setattr(delivery, "_downloads", delivery.Counter())
    monkeypatch.setattr(files, "DOWNLOAD_MIN_BYTES_PER_SECOND", floor)
    monkeypatch.setattr(files, "DOWNLOAD_RATE_GRACE_SECONDS", grace)
    parts = 8
    payload = b"x" * (parts * SEND_PART_BYTES)
    closed: list[bool] = []

    async def body():
        try:
            yield payload
        finally:
            closed.append(True)

    scope = _scope()
    response = files.jsonl_download(Request(scope), body(), headers={}, owner=OWNER)
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            await asyncio.sleep(0.02)
        sent.append(message)

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(response(scope, _connected, send), timeout=5)

    bodies = [message for message in sent if message["type"] == "http.response.body"]
    events = [getattr(record, "event", None) for record in caplog.records]
    if ended:
        # Ended mid-download, as when the client goes away: the last part never went.
        assert len(bodies) < parts
        assert all(message["more_body"] for message in bodies)
        assert events.count("stream_send_too_slow") == 1
    else:
        assert b"".join(message["body"] for message in bodies) == payload
        assert bodies[-1]["more_body"] is False
        assert "stream_send_too_slow" not in events
    assert "stream_send_timeout" not in events
    assert closed == [True]
    assert dict(delivery._downloads) == {}
