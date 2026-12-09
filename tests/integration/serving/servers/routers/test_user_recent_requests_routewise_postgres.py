"""``/user/recent-requests`` shows a user what RouteWise chose, not how it chose.

A free user with an API key calls a model routed by RouteWise over three
routes: a self-hosted vLLM server (a concurrency route), a cluster SGLang
server (on demand) and a quota-backed provider route. The gateway logs each
request with RouteWise's decision in ``api_logs.metadata->'routewise'``, for
operators: every failed attempt with its error, which can name the internal
host, port and resolved address of the endpoint that failed, or a key pool's
provider label, the caller's tier and the pool's key count; the ids of the
endpoints RouteWise weighed or excluded, with their costs, provider types,
latency estimates and LP weights; the quota and concurrency pools' state; and
the routing budget. The user's own read, ``GET /user/recent-requests``, returns
only the fields the console renders (``RecentRequestRouteWise``).

Everything is real -- the gateway's auth, user and chat routes, the shared
FixedRouter route table, RouteWise built by ``ModelRouterRegistry``, the
OpenAI-compatible adapter and the shared HTTP client against local upstream
servers, PostgreSQL -- except name resolution: the "internal" hostnames resolve
to 127.0.0.1 through a patched ``socket.getaddrinfo``, so no other host is
contacted. One state is set directly: the quota route's keys are put in
cooldown, as a provider 429 storm leaves them.

The assertions name what the user must not receive, and a failure lists what
leaked.
"""

from __future__ import annotations

import asyncio
import json
import socket
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import web
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, reset_upstream_limiter
from serving.http import AsyncHTTPClient
from serving.servers.deps import AppServices
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from tests.fixtures.auth_helpers import login_and_get_auth_headers
from tests.fixtures.routewise import _seed_quota_snapshots, _warm_envelope

pytest_plugins = ["tests.fixtures.auth_backend"]

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

MODEL = "rw-model"
#: Endpoint ids as the registry mints them (``registry._make_provider_id``).
LOCAL_VLLM = f"{MODEL}:local-12003"
CLUSTER_SGLANG = f"{MODEL}:sglang-30000"
QUOTA_API = f"{MODEL}:zai-api"

VLLM_HOST = "vllm-12003.gpu-cluster.internal"
SGLANG_HOST = "gpu-node-7.cluster.internal"
RELAY_HOST = "zai-relay.internal"
INTERNAL_HOSTS = (VLLM_HOST, SGLANG_HOST, RELAY_HOST)

#: Keys of the routewise block that carry the deployment's state rather than
#: the request's own outcome: the attempts on other endpoints, the candidate
#: set with its costs, latencies and weights, the quota and concurrency pools,
#: and the routing budget and reference costs.
STATE_KEYS = frozenset(
    {
        "failed_attempts",
        "fallback_excluded_endpoints",
        "candidate_costs_usd",
        "candidate_provider_types",
        "candidate_mean_ttft_sec",
        "candidate_mean_ttft_sources",
        "candidate_quota_remaining",
        "lp_weights",
        "quota_pool",
        "quota_source",
        "quota_remaining",
        "quota_used_fraction",
        "concurrency_pool",
        "sc_active",
        "sc_limit",
        "budget_usd",
        "lp_budget_usd",
        "api_reference_cost_usd",
        "api_cheapest_cost_usd",
        "L",
        "U",
    }
)


# -- local upstreams -------------------------------------------------------------------


@dataclass
class Upstreams:
    unavailable_port: int  # answers 503, as a vLLM server out of capacity does
    refused_port: int  # nothing listens: the connection is refused
    serving_port: int  # answers the completion, plain or as a stream

    def addresses(self) -> tuple[str, ...]:
        """Text that says where the gateway's upstreams are."""
        ports = (self.unavailable_port, self.refused_port, self.serving_port)
        return (*INTERNAL_HOSTS, "127.0.0.1", *(f":{port}" for port in ports))


async def _unavailable(request: web.Request) -> web.Response:
    return web.Response(status=503, text="Service Unavailable")


async def _completion(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    usage = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}
    if not body.get("stream"):
        return web.json_response(
            {
                "id": "chatcmpl-ok",
                "object": "chat.completion",
                "created": 1,
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hello"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": usage,
            }
        )
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    head = {"id": "chatcmpl-ok", "object": "chat.completion.chunk", "model": body.get("model")}
    for chunk in (
        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "hello"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": usage},
    ):
        await response.write(f"data: {json.dumps({**head, **chunk})}\n\n".encode())
    await response.write(b"data: [DONE]\n\n")
    await response.write_eof()
    return response


async def _serve(handler: Any) -> tuple[web.AppRunner, int]:
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


def _unused_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@pytest_asyncio.fixture
async def upstreams(monkeypatch):
    """Local upstream servers, reached under internal hostnames that resolve to 127.0.0.1."""
    real_getaddrinfo = socket.getaddrinfo

    def resolve(host: Any, *args: Any, **kwargs: Any) -> Any:
        return real_getaddrinfo("127.0.0.1" if host in INTERNAL_HOSTS else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    # One session for this test, on this test's loop; adapters take it when built.
    client = AsyncHTTPClient()
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=16, max_limit=16, acquire_timeout=5.0)
    )
    unavailable, unavailable_port = await _serve(_unavailable)
    serving, serving_port = await _serve(_completion)
    try:
        yield Upstreams(unavailable_port, _unused_port(), serving_port)
    finally:
        await client.close()
        await unavailable.cleanup()
        await serving.cleanup()
        reset_upstream_limiter()


# -- the gateway -----------------------------------------------------------------------


def _route(endpoint_id: str, base_url: str, **fields: Any) -> OpenAICompatAdapter:
    return OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider=fields.pop("provider", "vllm"),
            endpoint_id=endpoint_id,
            base_url=base_url,
            api_key=fields.pop("api_key", "sk-upstream"),
            context_length=32768,
            max_output_length=1024,
            supported_params=["temperature", "top_p", "max_tokens", "stream"],
            include_usage_in_stream=True,
            **fields,
        )
    )


def _routewise_model(
    upstreams: Upstreams, *, local_serves: bool = False, quota_keys_muted: bool = False
) -> tuple[FixedRouter, ModelRouterRegistry]:
    """The model's three routes, routed by RouteWise.

    RouteWise picks the cheapest feasible route (``budget_alpha`` 0) and, after
    a failure, the cheapest of the rest, so the order is fixed: the self-hosted
    concurrency route (cost 0), the cluster route (cheap on demand), then the
    quota-backed provider route (priced at the envelope's lower bound). The
    self-hosted route answers 503 unless ``local_serves``; the cluster route
    refuses the connection. With ``quota_keys_muted`` every key of the quota
    route's pool is in cooldown, as after a provider 429 storm.
    """
    local_port = upstreams.serving_port if local_serves else upstreams.unavailable_port
    local = _route(
        LOCAL_VLLM,
        f"http://{VLLM_HOST}:{local_port}/v1",
        provider_type="concurrency",
        concurrency={"limit": 4},
        pricing={"prompt": "0", "completion": "0"},
    )
    cluster = _route(
        CLUSTER_SGLANG,
        f"http://{SGLANG_HOST}:{upstreams.refused_port}/v1",
        provider="sglang",
        pricing={"prompt": "0.1", "completion": "0.2"},
    )
    keys = {"api_key": None, "api_keys": ["zk-1", "zk-2", "zk-3"]} if quota_keys_muted else {}
    quota = _route(
        QUOTA_API,
        f"http://{RELAY_HOST}:{upstreams.serving_port}/v1",
        provider="zhipu",
        provider_type="quota",
        quota_source={"provider": "zhipu", "usage_label": "5-hour prompts", "unit": "prompts"},
        quota={"limit": 600},
        pricing={"prompt": "3.0", "completion": "15.0"},
        **keys,
    )
    if quota_keys_muted:
        assert quota._key_pool is not None
        for state in quota._key_pool._keys:
            state.cooldown_until = time.monotonic() + 600
    table = FixedRouter()
    table.register_route(MODEL, [(local, 1.0), (cluster, 1.0), (quota, 1.0)])
    registry = ModelRouterRegistry(
        {MODEL: {"router": "routewise", "router_params": {"budget_alpha": 0.0}}},
        shared_fixed_router=table,
    )
    routewise = registry.get_router(MODEL)
    _seed_quota_snapshots(routewise, used=123.0)
    _warm_envelope(routewise, lower=1.0, upper=2.0, model_id=MODEL)
    return table, registry


@asynccontextmanager
async def _gateway(auth_backend: Any, table: FixedRouter, registry: ModelRouterRegistry):
    """The gateway's auth, user and chat routes over the test database."""
    from serving.servers.middleware.error import install_error_handlers
    from serving.servers.middleware.exception_handler import install_exception_handlers
    from serving.servers.routers import auth_routes, completions, user_routes

    operational_store, log_store, db_logger, _ = auth_backend
    completions_logger = CompletionsLogger(log_store=log_store)
    pricing = PricingLookup(router=table)
    app = FastAPI()
    app.state.services = AppServices(
        router=table,
        model_router_registry=registry,
        db_logger=db_logger,
        operational_store=operational_store,
        log_store=log_store,
        completions_logger=completions_logger,
        pricing_lookup=pricing,
        cost_tracker=CostTracker(op_store=operational_store, pricing=pricing),
    )
    install_error_handlers(app)
    install_exception_handlers(app)
    app.include_router(auth_routes.router)
    app.include_router(user_routes.router)
    app.include_router(completions.router)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        await completions_logger.stop()


async def _recent_request(
    client: AsyncClient, auth_backend: Any, user: dict[str, Any], *, stream: bool
) -> tuple[int, str, dict[str, Any]]:
    """Call the model with the user's API key, then read the user's recent requests.

    Returns the chat answer's status and body, and the one row the user's
    console session lists.
    """
    answer = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {user['api_key']}"},
        json={"model": MODEL, "messages": [{"role": "user", "content": "hello"}], "stream": stream},
    )
    pool = auth_backend[2].pool
    for _ in range(100):  # the request log is written in the background
        async with pool.acquire() as conn:
            if await conn.fetchval("SELECT count(*) FROM api_logs WHERE user_id = $1", user["id"]):
                break
        await asyncio.sleep(0.05)
    session = await login_and_get_auth_headers(
        client, email=user["email"], password=user["password"]
    )
    listing = await client.get("/user/recent-requests", headers=session)
    assert listing.status_code == 200, listing.text
    (row,) = listing.json()["requests"]
    return answer.status_code, answer.text, row


async def _stored_decision(auth_backend: Any, user: dict[str, Any]) -> dict[str, Any]:
    """The RouteWise decision the request log keeps of the user's one request."""
    async with auth_backend[2].pool.acquire() as conn:
        stored = await conn.fetchval(
            "SELECT metadata->'routewise' FROM api_logs WHERE user_id = $1", user["id"]
        )
    decision = json.loads(stored) if isinstance(stored, str) else stored
    assert isinstance(decision, dict), stored
    return decision


def _leaks(value: Any, words: tuple[str, ...], path: str = "") -> list[str]:
    """Each place in a recent-requests row that names an upstream or the deployment's state."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if path == "routewise" and key in STATE_KEYS and item not in (None, [], {}, 0):
                found.append(f"{here} = {json.dumps(item, default=str)}")
                continue
            named = [word for word in words if word in str(key)]
            if named:  # a map keyed by endpoint id
                found.append(f"{here} (key)  <- {', '.join(named)}")
            found.extend(_leaks(item, words, here))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_leaks(item, words, f"{path}[{index}]"))
    elif isinstance(value, str):
        hits = [word for word in words if word in value]
        if " configured)" in value:  # a key pool's key count
            hits.append("key count")
        if hits:
            found.append(f"{path} = {value!r}  <- {', '.join(hits)}")
    return found


def _assert_nothing_leaked(row: dict[str, Any], words: tuple[str, ...]) -> None:
    leaked = _leaks(row, words)
    assert not leaked, "GET /user/recent-requests returned:\n  " + "\n  ".join(leaked)


# -- the tests -------------------------------------------------------------------------


async def test_a_first_pick_shows_its_user_no_candidate_set_or_pool_state(
    auth_backend, test_user_with_key, upstreams, monkeypatch
):
    """No failure at all: the row still lists every route RouteWise weighed, and the pools."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    table, registry = _routewise_model(upstreams, local_serves=True)
    async with _gateway(auth_backend, table, registry) as client:
        status, body, row = await _recent_request(
            client, auth_backend, test_user_with_key, stream=False
        )

    assert status == 200, body
    assert (row["status_code"], row["error"], row["provider"]) == (200, None, "vllm")
    # The routes that did not serve the request are not the user's business.
    _assert_nothing_leaked(row, (*upstreams.addresses(), CLUSTER_SGLANG, QUOTA_API))
    assert row["routewise"] == {"selected_provider_type": "concurrency", "backup_won": False}


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
async def test_a_fallback_shows_its_user_no_upstream_address_or_routing_state(
    auth_backend, test_user_with_key, upstreams, monkeypatch, stream
):
    """Two failed routes, then the quota route answers: their errors stay out of the row."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    table, registry = _routewise_model(upstreams)
    async with _gateway(auth_backend, table, registry) as client:
        status, body, row = await _recent_request(
            client, auth_backend, test_user_with_key, stream=stream
        )

    assert status == 200, body
    # The answer the client got names no upstream: only the stored row does.
    assert not [word for word in upstreams.addresses() if word in body]
    assert (row["status_code"], row["error"], row["provider"]) == (200, None, "zhipu")
    _assert_nothing_leaked(row, (*upstreams.addresses(), LOCAL_VLLM, CLUSTER_SGLANG))
    assert row["routewise"] == {"selected_provider_type": "quota", "backup_won": False}


async def test_a_failed_request_shows_its_user_neither_address_nor_attempt(
    auth_backend, test_user_with_key, upstreams, monkeypatch
):
    """Every route fails: the row shows the scrubbed error, and none of the attempts."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    table, registry = _routewise_model(upstreams, quota_keys_muted=True)
    async with _gateway(auth_backend, table, registry) as client:
        status, body, row = await _recent_request(
            client, auth_backend, test_user_with_key, stream=False
        )

    # The last route had no key for a free caller: KeyPoolExhausted, a 429.
    assert status == 429, body
    assert not [word for word in upstreams.addresses() if word in body]
    assert row["error"] == "Rate limit exceeded"
    _assert_nothing_leaked(row, (*upstreams.addresses(), LOCAL_VLLM, CLUSTER_SGLANG))
    assert row["routewise"] == {"selected_provider_type": "quota", "backup_won": False}

    # Operators keep every attempt, each error as they are shown it: the
    # rejection's message, never the request URL its own text names.
    stored = await _stored_decision(auth_backend, test_user_with_key)
    attempts = stored["failed_attempts"]
    assert [attempt["endpoint_id"] for attempt in attempts] == [
        LOCAL_VLLM,
        CLUSTER_SGLANG,
        QUOTA_API,
    ]
    assert attempts[0]["error"] == "Service Unavailable"
    assert not [attempt for attempt in attempts if "http://" in attempt["error"]]
