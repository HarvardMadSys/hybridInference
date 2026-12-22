"""Compare direct Fixed routing with Nimbus leases on the same local workload.

    uv run --locked --with 'llm-nimbus[server]==0.3.0' --with psutil \
        python ops/dev/nimbus_lease_bench.py --concurrency 16 --prompt 1024

Both arms send every measured request directly to a paced mock SGLang in a
fresh process. Only the lease arm runs Nimbus. Its synthetic tokenizer counts
one token per ASCII character and a ZMQ event warms a shared prefix. One
unmeasured batch opens the connection pools. The mock emits one token every
25 ms with cumulative usage. Timings start at the router, after any pacing.
Use --arrival-ms 1 to stagger measured requests by 1 ms instead of a burst.
Use --json PATH for per-token timestamps, CPU costs and sampled peak RSS.
Use --check-policy to exercise offloads and queue decisions separately.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import multiprocessing
import socket
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from itertools import pairwise
from pathlib import Path
from statistics import mean

import aiohttp
import msgspec
import zmq
from aiohttp import web

MODEL = "bench"
QUEUE_CHECKS = {
    "eager": "declined_at_arrival",
    "lazy": "declined_at_cutoff",
    "certified_commit": "committed",
}
PAGE = 16
INTERVAL = 0.025
SPAWN = multiprocessing.get_context("spawn")


class Tokenizer:
    def chat_ids(self, messages, kwargs, tools):
        return list(messages[-1]["content"].encode("ascii"))


def serve_nimbus(listener, engine, folder, context, check):
    import uvicorn
    from llm_nimbus import SLO, Profile, Provider, StepModel
    from llm_nimbus.server.engines import Sglang
    from llm_nimbus.server.service import Service, create_app
    from llm_nimbus.server.telemetry import Telemetry
    from llm_nimbus.server.upstream import Upstream

    # Loose SLOs and ample KV make decisions independent of host timing.
    profile = Profile(
        name=MODEL,
        workload="chat",
        step=StepModel(1, 0.0001, 0, 1, 0.01, 0),
        slo=SLO(1000 if check else 30000, 0, 0, 1000),
        provider=Provider(100, 0, 25, 0, 0),
        # Each prompt fits one prefill chunk, but both together do not.
        # While the first is in flight, eager must offload the second.
        chunk_size_tokens=context if check else None,
        context_tokens=context,
        model_context_tokens=context * 2,
        kv_capacity_tokens=context * 256,
    )
    service = Service(
        profile,
        Sglang(Upstream(engine)),
        Tokenizer(),
        Telemetry(folder / "requests"),
        policy=check or "certified_commit",
        model=MODEL,
        poll_interval_s=0,
        lease_socket=folder / "lease.sock",
    )
    config = uvicorn.Config(create_app(service), log_level="error", access_log=False)
    uvicorn.Server(config).run(sockets=[listener])


def provider_app(events, lease):
    info = {
        "stream_interval": 1,
        "page_size": PAGE,
        "kv_events_config": {
            "publisher": "zmq",
            "endpoint": events,
            "bind": True,
        },
    }

    async def chat(request):
        data = await request.json()
        local = request.path == "/v1/chat/completions"
        length = len(data["messages"][-1]["content"])
        if local and not data.get("stream") and data["max_tokens"] == 1:
            # The server CLI probes tokenizer parity before accepting leases.
            return web.json_response({"usage": {"prompt_tokens": length}})
        if local:
            assert bool(data.get("rid")) == lease
            assert data["stream_options"] == {"include_usage": True, "continuous_usage_stats": True}
        cached = PAGE if local and data["messages"][-1]["content"].endswith("x") else 0
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if local and data["messages"][-1]["content"].startswith("s"):
            # Hold the first prefill past the second request's 170 ms cutoff.
            await asyncio.sleep(0.45)
        count = data["max_tokens"]
        for n in range(1, count + 1):
            await asyncio.sleep(INTERVAL)
            choice = {
                "index": 0,
                "delta": {"content": "L" if local else "C"},
                "finish_reason": "length" if n == count else None,
            }
            usage = {
                "prompt_tokens": length,
                "completion_tokens": n,
                "total_tokens": length + n,
                "prompt_tokens_details": {"cached_tokens": cached} if cached else None,
            }
            chunk = {"object": "chat.completion.chunk", "choices": [choice], "usage": usage}
            await response.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        chunk["choices"] = []
        await response.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        await response.write(b"data: [DONE]\n\n")
        return response

    async def settings(request):
        return web.json_response(info)

    async def loads(request):
        return web.json_response({"loads": []})

    app = web.Application()
    app.router.add_get("/v1/loads", loads)
    app.router.add_get("/server_info", settings)
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/cloud", chat)
    return app


def serve_providers(engine, cloud, events, lease):
    web.run_app(provider_app(events, lease), sock=[engine, cloud], access_log=None, print=None)


def adapter(url, local, context, lease_socket=None):
    from serving.adapters.base import ModelConfig
    from serving.adapters.openai_compat import OpenAICompatAdapter

    name = "local" if local else "cloud"
    return OpenAICompatAdapter(
        ModelConfig(
            id=MODEL,
            name=MODEL,
            provider=name,
            endpoint_id=name,
            base_url=url,
            deployment_type="self_hosted" if local else "provider_api",
            admission="nimbus" if lease_socket else None,
            extra_body={"stream_options": {"continuous_usage_stats": True}} if local else {},
            context_length=context * 2,
            chat_path=None if local else "/cloud",
            include_usage_in_stream=True,
            admission_lease_socket=str(lease_socket) if lease_socket else None,
        )
    )


async def request(router, i, args, offload=None):
    prompt = "x" * (args.prompt - 1) + ("x" if i else "y")
    if args.check_policy and i == 1:
        prompt = "s" * args.prompt
    if offload == "declined_over_context":
        prompt += "q" * (args.tokens + 1)
    messages = [{"role": "user", "content": prompt}]
    times, content, routing, usage = [], [], {}, {}
    start = time.monotonic()
    async for frame in router.stream_chat_completion(
        MODEL, messages, request_id=str(i), max_tokens=args.tokens
    ):
        if frame.strip() == "data: [DONE]":
            continue
        chunk = json.loads(frame.removeprefix("data: "))
        routing.update(chunk.get("_routing") or {})
        usage.update(chunk.get("usage") or {})
        for choice in chunk.get("choices", []):
            if text := choice["delta"].get("content"):
                times.append((time.monotonic() - start) * 1000)
                content.append(text)
    assert usage["prompt_tokens"] == len(prompt) and usage["completion_tokens"] == args.tokens, (
        usage
    )
    assert content == ["C" if offload else "L"] * args.tokens, (i, content)
    assert routing.get("offload") == offload, routing
    return times


async def measure(args, router, nimbus):
    import psutil

    processes = {"gateway": psutil.Process()}
    if nimbus:
        processes["nimbus"] = psutil.Process(nimbus.pid)
    samples = {name: [] for name in processes}

    def sample():
        for name, process in processes.items():
            cpu = process.cpu_times()
            samples[name].append(
                (time.monotonic(), cpu.user + cpu.system, process.memory_info().rss)
            )

    async def issue(i):
        if args.arrival_ms:
            await asyncio.sleep(max(0, start + (i - 1) * args.arrival_ms / 1000 - time.monotonic()))
        return await request(router, i, args)

    sample()
    start = time.monotonic()
    work = asyncio.gather(*(issue(i) for i in range(1, args.concurrency + 1)))
    while not work.done():
        await asyncio.wait([work], timeout=0.05)
        sample()
    times = await work
    stats = {}
    for name, rows in samples.items():
        cpu = rows[-1][1] - rows[0][1]
        stats[name] = {
            "cpu_ms_per_request": cpu * 1000 / args.concurrency,
            "cpu_pct": 100 * cpu / (rows[-1][0] - rows[0][0]),
            "peak_cpu_pct": max(100 * (b[1] - a[1]) / (b[0] - a[0]) for a, b in pairwise(rows)),
            "peak_rss_mib": max(r[2] for r in rows) / 2**20,
        }
    return times, stats


async def check_policy(router, args, state):
    decision = QUEUE_CHECKS[args.check_policy]
    async with asyncio.TaskGroup() as group:
        group.create_task(request(router, 1, args))
        while not (await state())["in_flight"]:
            await asyncio.sleep(0.005)
        group.create_task(request(router, 2, args, None if decision == "committed" else decision))
    await request(router, 3, args, "declined_over_context")
    return 3


async def warm_prefix(state, pub):
    event = {
        "type": "BlockStored",
        "block_hashes": [1],
        "token_ids": [ord("x")] * PAGE,
        "block_size": PAGE,
    }
    seq = 0
    while not (await state())["cache_mirror"]["pages"]:
        pub.send_multipart(
            [
                b"",
                seq.to_bytes(8, "big"),
                msgspec.msgpack.encode([0, [event], None]),
            ]
        )
        seq += 1
        await asyncio.sleep(0.01)


async def run_batch(args, router, nimbus=None, state=None, pub=None):
    async with asyncio.timeout(20 + 2 * args.tokens * INTERVAL):
        await request(router, 0, args)
        if nimbus:
            await warm_prefix(state, pub)
        await asyncio.gather(*(request(router, -i, args) for i in range(1, args.concurrency + 1)))
        if nimbus:
            while (await state())["completed"] < args.concurrency + 1:
                await asyncio.sleep(0.01)
    return await measure(args, router, nimbus)


async def run(args, lease, folder, stack):
    from routing.routers import FixedRouter
    from routing.strategies import build_router
    from serving.adapters.upstream_limiter import UpstreamConcurrencyLimiter, reset_upstream_limiter
    from serving.http import AsyncHTTPClient

    def listen():
        sock = stack.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        return sock, f"http://127.0.0.1:{sock.getsockname()[1]}"

    def spawn(target, *params):
        process = SPAWN.Process(target=target, args=params)
        process.start()
        stack.callback(process.join)
        stack.callback(process.terminate)
        return process

    pub = stack.enter_context(zmq.Context.instance().socket(zmq.PUB))
    port = pub.bind_to_random_port("tcp://127.0.0.1")
    (engine, direct), (cloud, remote) = listen(), listen()
    context = args.prompt + args.tokens
    spawn(serve_providers, engine, cloud, f"tcp://127.0.0.1:{port}", lease)
    reset_upstream_limiter(
        UpstreamConcurrencyLimiter(initial_limit=args.concurrency, max_limit=args.concurrency)
    )
    local = adapter(direct, True, context, folder / "lease.sock" if lease else None)
    fixed = FixedRouter()
    if not lease:
        fixed.register_route(MODEL, [(local, 1)])
        try:
            times, stats = await run_batch(args, fixed)
            return {"tokens_ms": times, **stats}
        finally:
            await AsyncHTTPClient.shared().close()

    from serving.adapters.nimbus_lease import close_nimbus_lease_clients

    listener, admin = listen()
    nimbus = spawn(serve_nimbus, listener, direct, folder, context, args.check_policy)
    fixed.register_route(MODEL, [(local, 1), (adapter(remote, False, context), 1)])
    router = build_router(
        "nimbus",
        {"cloud_ttft": {"fixed_ms": 800 if args.check_policy else 100, "per_input_token_ms": 0}},
    )
    router.attach_route_table(fixed, model_scope={MODEL})
    await router.start()
    try:
        async with aiohttp.ClientSession() as client:

            async def state():
                async with client.get(admin + "/router/state", raise_for_status=True) as response:
                    return await response.json()

            async with asyncio.timeout(20):
                await state()
                if args.check_policy:
                    await warm_prefix(state, pub)
                    count = await check_policy(router, args, state)
                    times, stats = [], {}
            if not args.check_policy:
                times, stats = await run_batch(args, router, nimbus, state, pub)
                count = 2 * args.concurrency + 1
            async with asyncio.timeout(5):
                while (snapshot := await state())["completed"] < count:
                    await asyncio.sleep(0.01)
                assert not any(
                    snapshot[key] for key in ("leases", "in_flight", "residents", "waiting")
                )
    finally:
        await router.stop()
        await AsyncHTTPClient.shared().close()
        await close_nimbus_lease_clients()
    records = [json.loads(line) for line in (folder / "requests").read_text().splitlines()]
    keys = (
        "route",
        "decision",
        "prompt_tokens",
        "cached_tokens_estimated",
        "cached_tokens_reported",
        "output_tokens",
    )
    decisions = {row["caller_request_id"]: tuple(row[k] for k in keys) for row in records}
    assert len(records) == len(decisions) == count
    if args.check_policy:
        assert decisions["2"][1] == QUEUE_CHECKS[args.check_policy], decisions
        assert decisions["1"][:2] == ("local", "admitted")
        assert decisions["3"][:2] == ("remote", "declined_over_context")
        if args.check_policy == "certified_commit":
            assert decisions["2"][3:5] == (PAGE, PAGE)
    else:
        assert decisions["0"][3:5] == (0, 0)
        for i in range(1, args.concurrency + 1):
            route, _, prompt, estimate, cached, output = decisions[str(i)]
            assert (route, prompt, estimate, cached, output) == (
                "local",
                args.prompt,
                PAGE,
                PAGE,
                args.tokens,
            )
        measured = (r for r in records if int(r["caller_request_id"]) > 0)
        first = min(measured, key=lambda r: r["dispatch_ms"])
        stats["first_dispatch_to_sent_ms"] = first["sent_ms"] - first["dispatch_ms"]
    return {"decisions": decisions, "tokens_ms": times, **stats}


def arm(args, lease):
    logging.disable(logging.INFO)
    with tempfile.TemporaryDirectory(dir="/tmp") as path, ExitStack() as stack:
        return asyncio.run(run(args, lease, Path(path), stack))


def percentiles(values):
    ordered = sorted(values)
    if not ordered:
        return "-"
    return "/".join(f"{ordered[round(p * (len(ordered) - 1))]:.2f}" for p in (0.5, 0.95, 0.99))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--prompt", type=int, default=1024)
    parser.add_argument(
        "--arrival-ms", "--pace-ms", type=float, default=0, help="gap between request starts"
    )
    parser.add_argument("--tokens", type=int, default=16)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--check-policy", choices=QUEUE_CHECKS, help="run a fixed scheduling check")
    args = parser.parse_args()
    if not 0 <= args.arrival_ms < float("inf"):
        parser.error("--arrival-ms must be finite and nonnegative")
    if args.check_policy:
        args.concurrency, args.prompt, args.tokens = 2, 128, 4
    if args.prompt <= PAGE or args.tokens < 2 or not 1 <= args.concurrency <= 128:
        parser.error("use --prompt > 16, --tokens >= 2 and --concurrency 1..128")

    results = {}
    for mode in ("lease",) if args.check_policy else ("fixed", "lease"):
        with ProcessPoolExecutor(1, mp_context=SPAWN) as pool:
            results[mode] = pool.submit(arm, args, mode == "lease").result()
    if args.json:
        args.json.write_text(json.dumps(results, indent=2))
    if args.check_policy:
        print(args.check_policy, results["lease"]["decisions"])
        return
    print(
        "| mode | TTFT p50/p95/p99 ms | mean TPOT ms | gap p50/p95/p99 ms | gateway/Nimbus CPU ms/req | gateway/Nimbus peak RSS MiB |"
    )
    print("|---|---|---|---|---|---|")
    for mode, result in results.items():
        times = result["tokens_ms"]
        ttft = percentiles(t[0] for t in times)
        tpot = mean((t[-1] - t[0]) / (len(t) - 1) for t in times)
        gap = percentiles(b - a for t in times for a, b in pairwise(t))
        cpu, rss = (
            "/".join(
                f"{result[proc][k]:.2f}" if proc in result else "-"
                for proc in ("gateway", "nimbus")
            )
            for k in ("cpu_ms_per_request", "peak_rss_mib")
        )
        print(f"| {mode} | {ttft} | {tpot:.2f} | {gap} | {cpu} | {rss} |")


if __name__ == "__main__":
    main()
