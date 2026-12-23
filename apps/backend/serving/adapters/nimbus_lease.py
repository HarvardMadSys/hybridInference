"""Nimbus admits one SGLang generation. The gateway owns its HTTP stream."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import Context
from typing import TYPE_CHECKING, Any

import aiohttp
from llm_nimbus.manager.client import ManagedBypass, lease_connection
from llm_nimbus.server.leases import AcquireError, ClientLease, DeclinedFrame, LeaseClient
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from serving.http import STREAM_SOCK_CONNECT_TIMEOUT_S

from .engine_admission import admission_lease_fields
from .upstream_limiter import EngineDeclined

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_CHAT = ("messages", "tools", "tool_choice", "chat_template_kwargs", "reasoning_effort")

# Workers have one event loop. Adapters are replaced on catalog refresh, so
# keep the multiplexed connection with the worker, not the individual route.
_clients: dict[str, LeaseClient] = {}
_locks: dict[str, asyncio.Lock] = {}


async def _client(path: str) -> LeaseClient:
    client = _clients.get(path)
    if client and client.is_open:
        return client
    async with (
        asyncio.timeout(STREAM_SOCK_CONNECT_TIMEOUT_S),
        _locks.setdefault(path, asyncio.Lock()),
    ):
        client = _clients.get(path)
        if client and client.is_open:
            return client
        if client:
            del _clients[path]
            await client.close()
        # The SDK's reader lives for the worker's lifetime. Do not retain
        # the first caller's credentials or request context in that task.
        client = await asyncio.create_task(LeaseClient.connect(path), context=Context())
        if client.hello.engine != "sglang":
            await client.close()
            raise ConnectionError("Nimbus leases require SGLang")
        _clients[path] = client
        return client


async def close_nimbus_lease_clients() -> None:
    """Flush leases and stop the SDK readers when the worker shuts down."""
    clients = list(_clients.values())
    _clients.clear()
    _locks.clear()
    await asyncio.gather(*(client.close() for client in clients))


@asynccontextmanager
async def engine_lease(
    path: str | None, payload: dict[str, Any], url: str, *, timeout: float | None
) -> AsyncIterator[ClientLease]:
    """Admit the same templated chat sent to SGLang and abort any unfinished stream."""
    if not path:
        raise ValueError("Nimbus admission requires a lease socket")
    async with AsyncExitStack() as stack:
        try:
            client = await stack.enter_async_context(lease_connection(path, url, connect=_client))
        except ManagedBypass as exc:
            raise EngineDeclined(exc.reason) from exc
        except TimeoutError:
            raise
        except (OSError, ValueError, BufferError) as exc:
            raise aiohttp.ClientConnectionError("Nimbus admission unavailable") from exc
        # A route's extra_body must not replace the prompt or fork a single grant.
        for key in ("input_ids", "prompt", "input_embeds", "prompt_embeds", "n", "best_of", "rid"):
            payload.pop(key, None)
        # validate_params normalizes the caller's limit to max_tokens. An alias
        # supplied by extra_body must not override that limit.
        alias = payload.pop("max_completion_tokens", None)
        limit = payload.get("max_tokens", alias)
        try:
            # A deployment can cap the wait for the first reply. By default
            # admission can queue longer than the socket connect timeout.
            async with asyncio.timeout(timeout):
                reply = await client.acquire(
                    **{key: payload[key] for key in _CHAT if key in payload},
                    max_tokens=limit,
                    **admission_lease_fields(),
                )
        except TimeoutError:
            raise
        except (OSError, ValueError, BufferError) as exc:
            raise aiohttp.ClientConnectionError("Nimbus admission unavailable") from exc

        if isinstance(reply, DeclinedFrame):
            raise EngineDeclined(
                reply.decision or "declined",
                ttft_left_ms=reply.ttft_left_ms,
                engine_request_id=reply.request_id,
            )
        if isinstance(reply, AcquireError):
            raise aiohttp.ClientResponseError(
                aiohttp.RequestInfo(URL(url), "POST", CIMultiDictProxy(CIMultiDict())),
                history=(),
                status=reply.code,
                message=reply.message,
            )

        async with reply:
            payload.update(reply.engine_fields)
            payload["stream_options"] = {"include_usage": True, "continuous_usage_stats": True}
            if limit is not None:
                payload["max_tokens"] = limit
            yield reply


def lease_token_count(value: object) -> int | None:
    """Accept only counts the lease protocol can encode as unsigned 64-bit integers."""
    return value if type(value) is int and 0 <= value < 2**64 else None


def complete_lease(
    lease: ClientLease,
    counted: int,
    usage: dict[str, Any] | None,
    prompt_tokens: int | None = None,
) -> None:
    """Fill gaps in the final usage block and report the engine's counts to Nimbus."""
    cached = None
    output = counted
    if usage:
        # A partial usage trailer can omit counts reported on earlier frames.
        if lease_token_count(usage.get("prompt_tokens")) is None:
            usage["prompt_tokens"] = lease.prompt_tokens if prompt_tokens is None else prompt_tokens
        if lease_token_count(usage.get("completion_tokens")) is None:
            usage["completion_tokens"] = counted
        output = usage["completion_tokens"]
        if lease_token_count(usage.get("total_tokens")) is None:
            usage["total_tokens"] = usage["prompt_tokens"] + output
        # Only Nimbus treats missing cache details in a usage block as zero.
        # Leave the gateway's cache accounting to the route's usage normalizer.
        details = usage.get("prompt_tokens_details")
        cached = 0
        if isinstance(details, dict):
            hits = lease_token_count(details.get("cached_tokens"))
            if hits is None:
                details.pop("cached_tokens", None)
            else:
                cached = hits
    # A lost socket cannot undo a finished generation. Never resubmit it.
    with suppress(OSError):
        lease.complete(output, cached)
