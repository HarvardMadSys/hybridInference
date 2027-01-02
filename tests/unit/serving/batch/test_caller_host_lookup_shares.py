"""One caller's host names that never answer leave lookup threads to other callers."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import threading
import time
from collections import Counter

import pytest
from fastapi import HTTPException

from serving import mcp_client
from serving.adapters import remote_media
from serving.batch import webhooks
from serving.batch.config import BatchConfig
from serving.servers.routers import batch_console

pytestmark = pytest.mark.unit


class _Events:
    """The part of the webhook store that records how a delivery went."""

    error = ""

    async def mark_failed(self, *, error: str, **_kwargs) -> None:
        self.error = error


async def _save(user: str, host: str) -> str:
    with pytest.raises(HTTPException) as refused:
        await batch_console._save_webhook(
            None, user, batch_console.WebhookSettings(url=f"https://{host}/hook"), role="admin"
        )
    return refused.value.detail


async def _deliver(user: str, host: str) -> str:
    events = _Events()
    await webhooks._send_event(
        {
            "id": f"evt_{host}",
            "user_id": user,
            "attempts": 1,
            "payload": {},
            "enabled": True,
            "secret_encrypted": webhooks.new_secret(),
            "url": f"https://{host}/hook",
        },
        webhook_store=events,
        worker_id="w",
        allow_private=False,
        decrypt=lambda secret: secret,
        receivers=webhooks._SlowReceivers(),
    )
    return events.error


async def _list_tools(user: str, host: str) -> str:
    with pytest.raises(mcp_client.McpError) as refused:
        await mcp_client.list_tools(f"https://{host}/mcp", user=user)
    return str(refused.value)


async def _call_tool(user: str, host: str) -> str:
    with pytest.raises(mcp_client.McpError) as refused:
        await mcp_client.call_tool(f"https://{host}/mcp", "tool", {}, user=user)
    return str(refused.value)


class _Names:
    """``socket.getaddrinfo``: ``*.silent.test`` waits for *answer*, any other is loopback.

    Every feature refuses a loopback address, so a lookup that worked reads
    "not allowed" and nothing is connected to.
    """

    def __init__(self) -> None:
        self.answer = threading.Event()
        self.lock = threading.Lock()
        self.waiting: Counter[str] = Counter()

    def __call__(self, host, port, *_args, **_kwargs):
        if host.endswith(".silent.test"):
            with self.lock:
                self.waiting[host.split(".")[1]] += 1  # <n>.<user>.silent.test
            self.answer.wait(20)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        time.sleep(0.02)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]


@pytest.fixture
def names(monkeypatch):
    fake = _Names()
    monkeypatch.setattr(socket, "getaddrinfo", fake)
    monkeypatch.setattr(remote_media, "_DNS_TIMEOUT_S", 2.0)
    monkeypatch.setattr(batch_console, "batch_config", lambda: BatchConfig(enabled=True))
    try:
        yield fake
    finally:
        fake.answer.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", [_save, _deliver, _list_tools, _call_tool])
async def test_callers_with_silent_hosts_leave_lookups_to_another(names, lookup):
    holders = [f"holder{n}" for n in range(4)]
    held = [
        asyncio.create_task(lookup(holder, f"{n}.{holder}.silent.test"))
        for holder in holders
        for n in range(4)
    ]
    try:
        async with asyncio.timeout(10):
            while names.waiting.total() < 8:
                await asyncio.sleep(0.01)

        assert "not allowed" in await lookup("another", "good.example.com")
        assert names.waiting == dict.fromkeys(holders, 2)
    finally:
        names.answer.set()
        with contextlib.suppress(Exception):
            await asyncio.gather(*held)


@pytest.mark.asyncio
async def test_a_caller_may_look_up_several_hosts_at_once(names):
    """Lookups past the caller's share wait for a turn; they are not refused."""
    answers = await asyncio.gather(
        *(_list_tools("one", f"mcp{n}.example.com") for n in range(16)),
        _save("one", "hook.example.com"),
    )

    assert all("not allowed" in answer for answer in answers)
