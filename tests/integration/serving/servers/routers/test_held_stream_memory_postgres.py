"""A held stream keeps no copy of a large field it does not forward, on the real app.

The app is ``create_app()`` on the PostgreSQL test database, called with a free
account's key; only the upstream is faked, and it holds each stream before its
first chunk, as an upstream slow to start does, until the test lets it go. The
route declares no option beyond ``temperature`` and ``max_tokens``, as a route
does by default, so it would drop ``thinking`` and ``reasoning_effort``, and it
takes no tools, so it would drop ``tool_choice``. Each body carries a pad of 16
Mi ASCII characters and one astral character, so the decoded pad takes four
bytes a character: 64 MiB that each held stream would keep if it kept the pad.
A pad that takes an option the chat request validates past the option's bound
is refused before anything is served (``serving.protocols.request_limits``);
one within the bound is served, and held. A pad the route forwards is held
once a stream, and no more: a Responses turn's system-level text, which the
chat request joins into one new string, stored or not.

The test reads the process's resident memory before three streams start and
while they are held, each time after collecting garbage and handing free heap
memory back to the system (glibc's ``malloc_trim``), so that memory the
allocator kept from earlier work is not counted. Its margins are generous: a
pad kept by every stream costs three times the bound.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import gc
import json
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.routing_runtime.bundle import PublishedModelBundle
from serving.routing_runtime.seeding import spec_from_existing_adapter
from serving.routing_runtime.snapshot import SnapshotStamp
from serving.routing_runtime.specs import CompiledEndpoint
from serving.servers.auth import generate_api_key, hash_api_key
from tests.fixtures.auth_helpers import seed_test_user

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.dbtest

MODEL = "held-model"
STREAMS = 3
#: The decoded pad, in MiB: 16 Mi characters of four bytes each.
PAD_MIB = 64
_PAD = b'"' + b"a" * (16 * 1024 * 1024) + "\U0001f600".encode() + b'"'
_PLACEHOLDER = "PAD-PLACEHOLDER"
_STATUS = Path("/proc/self/status")

CHAT = "/v1/chat/completions"
RESPONSES = "/v1/responses"
MESSAGES = "/v1/messages"

#: Representative E2E shapes across all three routes (full field/shape matrix
#: lives in ``test_completions_held_body.py``): where the pad goes, the status
#: its requests get, and the most three of them may add while held, in MiB.
CASES = [
    # Chat 200: a content field chat neither reads nor forwards is dropped.
    (CHAT, "system", _PAD, 200, PAD_MIB),
    # Chat 400: an option past its bound is refused before serving, not held.
    (CHAT, "thinking.pad", _PAD, 400, PAD_MIB),
    # Responses 200: unforwarded pad under an echoed field is dropped.
    (RESPONSES, "reasoning.pad", _PAD, 200, PAD_MIB),
    # Messages 200: forwarded body is held once per stream, shared with the log snapshot.
    (MESSAGES, "pad", _PAD, 200, STREAMS * PAD_MIB * 3 / 2),
]

#: Representative Responses joined system-text case persisted to PostgreSQL
#: (``store=True``); the remaining join shapes and ``store=False`` variants are
#: covered in ``test_completions_held_body.py``.
JOINED = {
    "instructions and a developer item": {
        "instructions": _PLACEHOLDER,
        "input": [
            {"role": "developer", "content": "Use tools."},
            {"role": "user", "content": "hi"},
        ],
    },
}


def _malloc_trim() -> Callable[[int], int] | None:
    name = ctypes.util.find_library("c")
    libc = ctypes.CDLL(name) if name else None
    return getattr(libc, "malloc_trim", None)


_TRIM = _malloc_trim()


def _live_mib() -> float:
    """The process's resident memory, in MiB, with no garbage and no free heap memory in it."""
    gc.collect()
    _TRIM(0)
    for line in _STATUS.read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    raise LookupError("VmRSS")


async def _until(predicate: Callable[[], bool], seconds: float = 120.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not predicate():
        assert loop.time() < deadline, "the condition was not reached in time"
        await asyncio.sleep(0.01)


class _HeldStream(BaseAdapter):
    """Waits for the test to release a stream before it sends the stream's first chunk."""

    def __init__(self, config: ModelConfig) -> None:
        super().__init__(config)
        self.release = asyncio.Event()
        self.streaming = 0

    async def chat_completion(self, messages, **params):
        return self.format_response(content="ok", model=self.config.id)

    async def stream_chat_completion(self, messages, **params):
        self.streaming += 1
        await self.release.wait()
        yield self.format_stream_chunk("ok", self.config.id, role="assistant")
        yield self.format_stream_chunk("", self.config.id, finish_reason="stop")
        yield "data: [DONE]\n\n"


@pytest_asyncio.fixture
async def free_key(auth_app) -> str:
    store = auth_app.state.services.operational_store
    user = await seed_test_user(store)
    api_key = generate_api_key()
    await store.create_key(
        key_hash=hash_api_key(api_key),
        key_prefix=api_key[:12],
        user_id=user["id"],
        account_id=user["id"],
        quota_daily_cost_usd=Decimal("100.00"),
    )
    return api_key


def _joined_body(fields: dict[str, Any], *, store: bool) -> bytes:
    """A streamed Responses request of *fields*, *store* set, its placeholder the pad."""
    body = {"model": MODEL, "stream": True, "max_output_tokens": 16, "store": store, **fields}
    raw = json.dumps(body, separators=(",", ":")).encode()
    return raw.replace(json.dumps(_PLACEHOLDER).encode(), _PAD)


def _body(route: str, where: str | None, pad: bytes = _PAD) -> bytes:
    """A streamed request to *route* whose field at the dotted path *where* is *pad*."""
    if route == RESPONSES:
        body: dict[str, Any] = {
            "model": MODEL,
            "stream": True,
            "max_output_tokens": 16,
            "input": "hi",
            "reasoning": {"effort": "low"},
            "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}}],
        }
    else:
        body = {
            "model": MODEL,
            "stream": True,
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "hi"}],
        }
    if route == CHAT:
        body["thinking"] = {"type": "enabled"}
        body["tool_choice"] = {"type": "function", "function": {"name": "f"}}
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "n"}}
        body["stop"] = ["\n\n"]
    if route == MESSAGES:
        body["metadata"] = {"user_id": "u"}
    if where is not None:
        *path, name = where.split(".")
        node: Any = body
        for step in path:
            node = node[int(step)] if isinstance(node, list) else node[step]
        node[int(name) if isinstance(node, list) else name] = _PLACEHOLDER
    raw = json.dumps(body, separators=(",", ":")).encode()
    return raw.replace(json.dumps(_PLACEHOLDER).encode(), pad)


async def _added_while_held(
    app: Any,
    client: AsyncClient,
    upstream: _HeldStream,
    route: str,
    body: bytes,
    key: str,
    status: int = 200,
) -> tuple[float, list[str]]:
    """Hold three streams of *body*, and return the MiB they add to the process's memory.

    Returned with the streams' text. Each request must be answered *status*:
    one refused is not held, and the memory it adds is what is left of it
    once it is answered. Once the streams end, it waits for their log rows to
    be written, so that the next measurement does not start with this one's
    requests still alive.
    """
    upstream.release, upstream.streaming = asyncio.Event(), 0
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    before = _live_mib()
    posts = []
    for held in range(1, STREAMS + 1):
        posts.append(asyncio.create_task(client.post(route, content=body, headers=headers)))
        await _until(lambda held=held: upstream.streaming >= held or posts[-1].done())
    added = _live_mib() - before
    upstream.release.set()
    responses = await asyncio.gather(*posts)
    assert [response.status_code for response in responses] == [status] * STREAMS, [
        response.text[:300] for response in responses
    ]
    if status != 200:
        assert upstream.streaming == 0
    rows = app.state.services.completions_logger
    await _until(lambda: rows.pending()["finished"])
    return added, [response.text for response in responses]


async def _stored(app: Any, streams: list[str]) -> int:
    """How many of the Responses *streams* answered have their turn stored."""
    ids = [
        json.loads(event.removeprefix("data: "))["response"]["id"]
        for stream in streams
        for event in stream.splitlines()
        if event.startswith("data: ") and '"response.completed"' in event[:100]
    ]
    async with app.state.services.db_pools.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM openai_responses WHERE id = ANY($1::text[])", ids
        )


async def test_held_streams_keep_no_pad_they_do_not_forward(
    auth_app, free_key, monkeypatch
) -> None:
    if not _STATUS.exists() or _TRIM is None:
        pytest.skip("reads resident memory from /proc, with glibc's malloc_trim")
    upstream = _HeldStream(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider="held-upstream",
            base_url="https://held-upstream.example.test/v1",
            api_key="sk-held",
            endpoint_id=f"{MODEL}:held",
            context_length=8192,
            max_output_length=4096,
            supported_params=["temperature", "max_tokens"],
            pricing={"prompt": "0.1", "completion": "0.2"},
        )
    )
    services = auth_app.state.services
    ep_id = f"{MODEL}:held"
    bundle_table = FixedRouter(
        health_registry=services.router.endpoint_health_registry,
        dispatch_gate=services.live_routing_table.security_gate,
    )
    bundle_table.register_route(MODEL, [(upstream, 1.0)])
    route = bundle_table.routes[MODEL]
    ep_spec = spec_from_existing_adapter(
        model_id=MODEL,
        model_type="chat",
        route_id=ep_id,
        endpoint_id=ep_id,
        weight=1.0,
        adapter=upstream,
        origin="runtime_candidate",
    )
    # Publish as a runtime model so the route refresh does not retire it for
    # lacking a stored catalog entry.
    services.live_routing_table.publish(
        PublishedModelBundle(
            model_id=MODEL,
            model_type="chat",
            origin="runtime",
            aliases=(),
            required_role="free",
            strategy="fixed",
            stamp=SnapshotStamp("runtime-test", 1, 0, 0),
            endpoints=(
                CompiledEndpoint(
                    spec=ep_spec,
                    fingerprint=ep_spec.adapter_fingerprint(),
                    adapter=upstream,
                    reused=False,
                ),
            ),
            route=route,
            route_table=bundle_table,
            router=bundle_table,
        )
    )
    added = {}
    transport = ASGITransport(app=auth_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=300) as client:
        # Each route serves once before it is measured, with a small pad, so
        # that what its first request sets up is not counted.
        for route in (CHAT, RESPONSES, MESSAGES):
            await _added_while_held(auth_app, client, upstream, route, _body(route, None), free_key)
        for route, where, pad, status, most in CASES:
            body = _body(route, where, pad)
            mib, _ = await _added_while_held(
                auth_app, client, upstream, route, body, free_key, status
            )
            added[f"{route} {where} {len(pad)} {status}"] = (round(mib), most)
        # Turns are stored as a deployment that keeps full content stores them.
        monkeypatch.setattr(auth_app.state.services.responses_store, "persist_enabled", True)
        for case, fields in JOINED.items():
            body = _joined_body(fields, store=True)
            mib, streams = await _added_while_held(
                auth_app, client, upstream, RESPONSES, body, free_key
            )
            added[f"{RESPONSES} {case} store=True"] = (round(mib), STREAMS * PAD_MIB * 3 / 2)
            stored = await _stored(auth_app, streams)
            assert stored == STREAMS, (case, stored)

    assert {case: mib for case, (mib, most) in added.items() if mib >= most} == {}, added
