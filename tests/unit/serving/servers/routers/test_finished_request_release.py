"""A request leaves nothing behind once it is over, served or not.

What is left of its prompt is followed by a weak reference. The collector is off here
because it hides what a reference cycle keeps until the next full collection.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import weakref
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest
from fastapi import HTTPException, Request

from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.routing_runtime.fence import RoutingSecurityGate
from serving.servers.deps import AppServices
from serving.servers.routers import anthropic_messages, completions
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.surfaces.context import UNTRACKED, ClientOrigin, ExecutionContext
from serving.utils.request_ip import ClientIpInfo

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = pytest.mark.unit

MODEL = "m"


class _Prompt(str):
    """A prompt a weak reference can follow."""


class _Provider:
    """The adapter's HTTP client: serves a request, fails it, or lets its client wait and leave.

    A frame here keeps the error it raises, as the HTTP library's own frames do.
    """

    def __init__(self, fails: str | None) -> None:
        self.fails = fails
        self.asked = asyncio.Event()

    def _fail(self, when: str) -> None:
        if self.fails == when:
            error = aiohttp.ClientConnectionError("connection lost")
            raise error

    async def json_post(self, **_kw: Any) -> dict[str, Any]:
        self._fail("at_once")
        self.asked.set()
        if self.fails == "client_leaves":
            await asyncio.Event().wait()
        return {
            "choices": [
                {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            ]
        }

    async def stream_post(self, **_kw: Any) -> AsyncIterator[str]:
        self._fail("at_once")
        yield 'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}'
        self._fail("midway")
        yield 'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}'
        yield "data: [DONE]"


def _gateway(provider: _Provider) -> AppServices:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="example",
            base_url="https://api.example.com/v1",
            api_key="k",
            context_length=8192,
            supported_params=["max_tokens", "stream"],
        )
    )
    adapter.http = provider  # type: ignore[assignment]
    # The gate checks the request again right before it is sent, so it holds the messages.
    router = FixedRouter(dispatch_gate=RoutingSecurityGate())
    router.register_route(MODEL, [(adapter, 1.0)])
    pricing = PricingLookup(router=router)
    return AppServices(
        router=router,
        completions_logger=CompletionsLogger(log_store=None),
        pricing_lookup=pricing,
        cost_tracker=CostTracker(op_store=None, pricing=pricing),
    )


def _context(path: str) -> ExecutionContext:
    ip = ClientIpInfo(
        client_ip="unknown",
        peer_ip="unknown",
        source="test",
        trusted_proxy_headers=False,
        resolved=False,
    )
    return ExecutionContext(
        user_ctx={"user_id": "user-1", "role": "free", "authenticated": True},
        origin=ClientOrigin.for_batch(path=path, ip=ip, user_agent="test"),
        admission=UNTRACKED,
        batch=None,
        timeout_probe=None,
    )


async def _chat(services: AppServices, body: dict[str, Any]) -> str:
    """Send *body* to the chat surface; return what the client reads."""
    outcome = await completions.execute_chat(
        body,
        _context("/v1/chat/completions"),
        completions.ChatServices(
            router=services.router,
            model_router_registry=services.model_router_registry,
            visibility=None,
            log_store=None,
            completions_logger=services.completions_logger,
            pricing_lookup=services.pricing_lookup,
            cost_tracker=services.cost_tracker,
            app_services=services,
        ),
        completions.ChatOptions.online(None),
    )
    if isinstance(outcome, completions.ChatStream):
        await outcome.prime()
        return "".join([frame async for frame in outcome.frames()])
    return str(outcome.body)


async def _messages(services: AppServices, body: dict[str, Any]) -> str:
    """Send *body* to the Messages surface; return what the client reads."""
    outcome = await anthropic_messages.execute_messages(
        body,
        _context("/v1/messages"),
        anthropic_messages.MessagesServices(
            router=services.router,
            log_store=None,
            op_store=None,
            visibility=None,
            completions_logger=services.completions_logger,
            app_services=services,
        ),
        anthropic_messages.MessagesConstraints.online(),
    )
    if isinstance(outcome, anthropic_messages.MessagesStream):
        return b"".join([frame async for frame in outcome.frames]).decode()
    if isinstance(outcome, anthropic_messages.MessagesError):
        return f"error: {outcome.message}"
    return str(outcome.body)


async def _request(
    surface: Any, provider: _Provider, stream: bool
) -> tuple[str, weakref.ref[_Prompt]]:
    """Send one request in a task of its own, as a server runs it."""
    services = _gateway(provider)
    prompt = _Prompt("hi")
    body = {
        "model": MODEL,
        "max_tokens": 5,
        "stream": stream,
        "messages": [{"role": "user", "content": prompt}],
    }

    async def send() -> str:
        try:
            return await surface(services, body)
        except HTTPException as exc:
            request = Request({"type": "http", "path": "/", "method": "POST", "headers": []})
            handle = anthropic_messages.anthropic_aware_http_exception_handler
            return (await handle(request, exc)).body.decode()

    task = asyncio.create_task(send())
    if provider.fails == "client_leaves":
        await provider.asked.wait()
        task.cancel()
        await asyncio.wait([task])
        return "error: the client left", weakref.ref(prompt)
    return await task, weakref.ref(prompt)


@pytest.fixture
def no_collector() -> Iterator[None]:
    gc.collect()
    gc.disable()
    # pytest keeps every log record, and with it the frames of a logged error.
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(logging.NOTSET)
        gc.enable()


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize(
    ("stream", "fails"),
    [
        (False, None),
        (True, None),
        (False, "at_once"),
        (True, "at_once"),
        (True, "midway"),
        (False, "client_leaves"),
    ],
    ids=[
        "plain",
        "stream",
        "plain-fails",
        "stream-fails",
        "stream-breaks-off",
        "client-leaves",
    ],
)
@pytest.mark.parametrize("surface", [_chat, _messages])
async def test_a_finished_request_releases_its_prompt(
    surface: Any, stream: bool, fails: str | None
) -> None:
    answer, prompt = await _request(surface, _Provider(fails), stream)
    # Cancelled readers and closed generators finish a few turns of the loop later.
    for _ in range(5):
        await asyncio.sleep(0)

    assert ("error" in answer) is (fails is not None)
    assert prompt() is None
