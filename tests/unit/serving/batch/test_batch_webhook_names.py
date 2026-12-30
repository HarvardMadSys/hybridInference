"""The host names callers give are looked up apart from every other name."""

from __future__ import annotations

import asyncio
import concurrent.futures
import socket
import threading

import pytest

from serving import mcp_client
from serving.batch import webhooks

pytestmark = pytest.mark.unit

SILENT = "https://silent.example.com/hook"


async def _save() -> None:
    with pytest.raises(webhooks.WebhookTargetRefused, match="does not resolve"):
        await webhooks.check_resolves_public(SILENT, allow_private=False)


async def _deliver() -> None:
    delivered, _status, error = await webhooks.deliver(
        url=SILENT,
        secret=webhooks.new_secret(),
        event_id="evt_1",
        payload={"id": "evt_1"},
        allow_private=False,
    )
    assert (delivered, error) == (False, "The webhook host does not resolve.")


async def _connect_mcp_server() -> None:
    with pytest.raises(mcp_client.McpError, match="could not be resolved"):
        await mcp_client._resolve_target(SILENT)


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", [_save, _deliver, _connect_mcp_server])
async def test_a_callers_host_is_looked_up_apart_from_other_names(monkeypatch, lookup):
    asked, answer = threading.Event(), threading.Event()

    def getaddrinfo(host, port, *_args, **_kwargs):
        if host == "silent.example.com":
            asked.set()
            answer.wait(10)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    loop = asyncio.get_running_loop()
    # One thread, so that a caller's lookup on it would show.
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=1))
    waiting = asyncio.create_task(lookup())
    try:
        while not asked.is_set():
            await asyncio.sleep(0.01)
        async with asyncio.timeout(2):
            assert await loop.getaddrinfo("provider.example.com", 443)
    finally:
        answer.set()
        await waiting
