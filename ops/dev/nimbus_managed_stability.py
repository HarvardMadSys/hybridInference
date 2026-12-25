"""Exercise managed Nimbus locally, with no model downloads, GPU or database.

    uv run --locked --extra nimbus-manager python ops/dev/nimbus_managed_stability.py

Two worker processes run the gateway's actual streaming router and adapters.
The manager and Nimbus run as real CLI children. Use an in-memory catalog
row for restore validation, and the production refusal mapper for HTTP status
codes. SGLang, cloud and tokenizer vocabulary are synthetic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import aiohttp
import zmq
from aiohttp import web
from llm_nimbus import SLO, Profile, Provider, StepModel
from llm_nimbus.manager.client import ManagerClient
from llm_nimbus.manager.contract import lease_path, runtime_dir
from nimbus_lease_bench import MODEL, adapter, provider_app, warm_prefix

from routing.protocols import RoutingRequestOptions
from routing.routers import AllCircuitsOpenError, FixedRouter
from routing.strategies import build_router
from serving.adapters.nimbus_lease import close_nimbus_lease_clients, engine_lease
from serving.http import AsyncHTTPClient
from serving.servers.routers.routing_refusal import routing_refusal

ID = "demo"
MESSAGES = [{"role": "user", "content": "x" * 32}]


def profile(folder):
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Split
    from transformers import PreTrainedTokenizerFast

    tokenizer = Tokenizer(WordLevel({chr(i): i for i in range(128)}, unk_token="?"))
    tokenizer.pre_tokenizer = Split("", behavior="isolated")
    PreTrainedTokenizerFast(
        tokenizer_object=tokenizer, chat_template="{{ messages[-1]['content'] }}"
    ).save_pretrained(folder)
    return Profile(
        name=str(folder),
        workload="chat",
        step=StepModel(1, 0.0001, 0, 1, 0.01, 0),
        slo=SLO(30000, 0, 0, 1000),
        provider=Provider(100, 0, 25, 0, 0),
        context_tokens=4096,
        model_context_tokens=8192,
        kv_capacity_tokens=65536,
    ).to_json()


@asynccontextmanager
async def process(*args):
    child = await asyncio.create_subprocess_exec(sys.executable, *args)
    try:
        yield child
    finally:
        if child.returncode is None:
            child.terminate()
            try:
                await asyncio.wait_for(child.wait(), 10)
            except TimeoutError:
                child.kill()
                await child.wait()


@asynccontextmanager
async def gateway(url, cloud):
    fixed = FixedRouter()
    local = adapter(url + "/v1", True, 4096, lease_path(ID))
    fixed.register_route(MODEL, [(local, 1), (adapter(cloud, False, 4096), 1)])
    router = build_router(
        "nimbus",
        {
            "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0},
            "cloud_max_input_tokens": 128,
        },
    )
    router.attach_route_table(fixed, model_scope={MODEL})
    await router.start()
    try:
        yield router
    finally:
        await router.stop()
        await close_nimbus_lease_clients()
        await AsyncHTTPClient.shared().close()


async def stream(router, tokens=3, *, offload=None, pin=False, messages=MESSAGES, cloud_only=False):
    output, routing = [], {}
    options = RoutingRequestOptions(pin_provider="local") if pin else None
    async for chunk in router.stream_chat_completion(
        MODEL, messages, max_tokens=tokens, routing_options=options
    ):
        if not isinstance(chunk, dict):
            continue
        routing.update(chunk.get("_routing") or {})
        output.extend(choice["delta"].get("content", "") for choice in chunk.get("choices", []))
    assert "".join(output) == ("C" if offload or cloud_only else "L") * tokens, (output, routing)
    assert routing.get("offload") == offload, routing


async def reconcile(client, document, force_pid=None):
    result = await client.reconcile(
        document, force_id=ID if force_pid else None, force_pid=force_pid
    )
    return result["instances"][ID]


async def state(client, status, check=lambda item: True):
    async with asyncio.timeout(40):
        while True:
            result = (await client.state())["instances"][ID]
            if (
                result["state"] == status
                and (status != "running" or result["router_state"])
                and check(result)
            ):
                return result
            await asyncio.sleep(0.05)


async def old_worker(document, cloud):
    client = ManagerClient()
    async with gateway(document["instances"][ID]["engine_url"], cloud) as router:
        await reconcile(client, document)
        await asyncio.gather(stream(router, 96), reconcile(client, document))


async def rolling(client, doc, pub, cloud):
    pid = (await state(client, "running"))["pid"]

    async def snapshot():
        return (await state(client, "running"))["router_state"]

    await warm_prefix(snapshot, pub)
    url = doc["instances"][ID]["engine_url"]
    async with process(__file__, "--old-worker", json.dumps(doc), cloud) as old:
        await state(client, "running", lambda s: s["router_state"]["leases"])
        async with gateway(url, cloud) as router:
            doc["revision"] += 1
            current, stale, _ = await asyncio.gather(
                reconcile(client, doc),
                reconcile(client, dict(doc, revision=0, instances={})),
                stream(router),
            )
            assert current["pid"] == stale["pid"] == pid
            assert await old.wait() == 0
            await stream(router)
    result = await state(client, "running", lambda s: s["router_state"]["completed"] >= 3)
    assert result["pid"] == pid and result["restart_count"] == 0, result
    assert result["router_state"]["cache_mirror"]["pages"] > 0, result
    print(f"PASS rolling upgrade: PID {pid}, cache retained, 3 completed streams", flush=True)


class SettingsOnlyDatabase:
    """Both stores and their connection, for a routing snapshot of nothing but settings."""

    def __init__(self, settings):
        self.settings = settings
        self.get_model_visibility_override = AsyncMock(return_value=None)

    @asynccontextmanager
    async def connection(self, **_options):
        yield self

    transaction = connection

    def on_connection(self, _conn):
        return self

    async def fetchrow(self, _sql, _source):
        return {"epoch": "stability", "revision": 1, "contracts": {}}

    async def fetch(self, sql, _keys):
        return self.settings if "site_settings" in sql else []

    def __getattr__(self, name):
        if not name.startswith("list_"):
            raise AttributeError(name)
        return AsyncMock(return_value=[])


async def inline_switch(client, url, cloud):
    """Exercise the actual model reconciler against a warm SGLang lease server."""
    from routing.model_router_registry import ModelRouterRegistry
    from serving.config import nimbus_routes
    from serving.servers.deps import AppServices

    pid = (await state(client, "running"))["pid"]
    fixed = FixedRouter()
    remote = adapter(cloud, False, 4096)
    fixed.register_route(MODEL, [(remote, 1)])
    registry = ModelRouterRegistry(
        models_config={MODEL: {"router": "fixed"}}, shared_fixed_router=fixed
    )
    services = AppServices(router=fixed, model_router_registry=registry)
    engine = {
        "route_id": "nimbus-0000000000000001",
        "instance_id": ID,
        "base_url": url + "/v1",
        "provider_model_id": MODEL,
        "api_key_id": None,
        "admission_lease_socket": lease_path(ID),
        "weight": 1.0,
        "disabled": False,
    }
    try:
        for active in (True, False, True):
            model = {
                "active": active,
                "remote_strategy": "fixed",
                "engines": [engine],
                "cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0},
                "cloud_max_input_tokens": 128,
            }
            store = SettingsOnlyDatabase(
                [
                    {"key": f"model_router_strategy:{MODEL}", "value": "fixed"},
                    {"key": nimbus_routes.SETTING_KEY, "value": json.dumps({MODEL: model})},
                ]
            )
            await services.routing_reconciler.reconcile_model(
                MODEL, config_store=store, op_store=store
            )
            await stream(registry.get_router(MODEL), cloud_only=not active)
            assert (await state(client, "running"))["pid"] == pid
            if not active:
                assert fixed.routes[MODEL].adapters == [(remote, 1)]
    finally:
        for router in services.managed_routers:
            await router.stop()
        await close_nimbus_lease_clients()
        await AsyncHTTPClient.shared().close()
    print("PASS inline routing: Nimbus → Fixed → Nimbus, local/cloud/local, same PID", flush=True)


async def restart(client, doc, router, force):
    old = (await state(client, "running"))["pid"]
    active = asyncio.create_task(stream(router, 128))
    try:
        await state(client, "running", lambda s: s["router_state"]["leases"])
        await stream(router)
        doc["revision"] += 1
        spec = doc["instances"][ID]
        if force:
            spec["restart_generation"] = 1
        else:
            spec["policy"] = "eager"
        await reconcile(client, doc, force_pid=old if force else None)
        if force:
            try:
                await asyncio.wait_for(active, 2)
            except aiohttp.ClientConnectionError as exc:
                assert "lease lost" in str(exc), exc
            else:
                raise AssertionError("force restart did not terminate the active lease")
        else:
            await state(client, "draining", lambda s: s["draining_requests"] > 0)
            await stream(router, offload="nimbus_draining")
            await asyncio.sleep(1)
            assert not active.done()
            assert (await state(client, "draining"))["pid"] == old
            await active
    finally:
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)
    result = await state(client, "running", lambda s: s["pid"] != old)
    assert result["router_state"]["policy"] == "eager"
    await stream(router)
    print("PASS force restart" if force else "PASS drain and change policy", flush=True)


async def crash(client, router):
    before = await state(client, "running")
    old = before["pid"]
    os.kill(old, signal.SIGKILL)
    await state(client, "backoff")
    assert not (runtime_dir() / ID / "bypass").exists()
    for name in ("admin.sock", "lease.sock"):
        path = runtime_dir() / ID / name
        assert path.is_socket(), path
        try:
            _, writer = await asyncio.open_unix_connection(path)
        except ConnectionRefusedError:
            continue
        writer.close()
        raise AssertionError(f"{path} is still accepting connections")
    result = await state(client, "running", lambda s: s["pid"] != old)
    assert result["restart_count"] == before["restart_count"] + 1, result
    await stream(router)
    print(f"PASS SIGKILL recovery and reconnect: {old} -> {result['pid']}", flush=True)


async def check_binding(client, doc, new_url):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from serving.config.app_config_store import ConfigRow
    from serving.config.nimbus_catalog import validate_instance_change, validate_restored_bindings
    from serving.routing_runtime.errors import RoutingRuntimeError

    old_url = doc["instances"][ID]["engine_url"]
    route = {
        "kind": "sglang",
        "deployment_type": "self_hosted",
        "base_url": old_url + "/v1",
        "admission": "nimbus",
        "admission_lease_socket": lease_path(ID),
    }
    catalog = {"models": [{"id": MODEL, "provider": "sglang", "route": [route]}]}
    after = dict(
        doc,
        revision=doc["revision"] + 1,
        instances={ID: dict(doc["instances"][ID], engine_url=new_url)},
    )
    tx = AsyncMock()
    tx.fetch_all.return_value = {"MODEL_CATALOG": ConfigRow("MODEL_CATALOG", json.dumps(catalog))}
    pid = (await state(client, "running"))["pid"]
    await validate_restored_bindings(tx, doc)
    try:
        await validate_instance_change(tx, doc, after)
    except (RoutingRuntimeError, HTTPException) as exc:
        assert exc.status_code == 409, exc
    else:
        raise AssertionError("an instance edit moved a bound engine")
    try:
        await validate_restored_bindings(tx, after)
    except (RoutingRuntimeError, HTTPException) as exc:
        assert exc.status_code == 422 and "base_url" in exc.detail, exc
    else:
        raise AssertionError("save accepted stale URL")
    try:
        async with engine_lease(lease_path(ID), {"messages": MESSAGES}, new_url, timeout=2):
            raise AssertionError("managed lease accepted a different engine")
    except aiohttp.ClientConnectionError as exc:
        assert "mismatch" in str(exc), exc
    assert (await state(client, "running"))["pid"] == pid
    print("PASS bound engine move blocked, catalog 422 and runtime mismatch rejection", flush=True)


async def disable(client, doc, router):
    await stream(router)
    doc["revision"] += 1
    doc["instances"][ID]["enabled"] = False
    await reconcile(client, doc)
    await state(client, "stopped")
    await stream(router, offload="nimbus_disabled")
    over_cap = [{"role": "user", "content": "long " * 500}]
    for args, reason in [
        ({"pin": True}, "caller chose"),
        ({"messages": over_cap}, "cloud_max_input_tokens"),
    ]:
        try:
            await stream(router, **args)
        except AllCircuitsOpenError as exc:
            refusal = routing_refusal(exc, model=MODEL, request_id=None)
            assert refusal.status == 503 and refusal.retry_after, refusal
            assert "nimbus_disabled" in str(exc) and reason in str(exc), exc
        else:
            raise AssertionError("cloud fallback violated a routing constraint")
    status = router.get_provider_status()["local"]
    assert status["circuit_state"] == "closed" and status["last_error_status"] is None, status
    print("PASS disabled: cloud offload, closed circuit, pin and over-cap 503", flush=True)


async def run(root, pub):
    events = f"tcp://127.0.0.1:{pub.bind_to_random_port('tcp://127.0.0.1')}"
    aborted = []

    async def abort(request):
        aborted.append((await request.json())["rid"])
        return web.json_response({})

    app = provider_app(events, True)
    app.router.add_post("/abort_request", abort)
    runner = web.AppRunner(app, handler_cancellation=True, access_log=None)
    await runner.setup()
    try:
        for _ in range(3):
            await web.TCPSite(runner, "127.0.0.1", 0).start()
        first, second, cloud = [f"http://{host}:{port}" for host, port in runner.addresses]
        doc = {
            "epoch": "0",
            "revision": 1,
            "instances": {
                ID: {
                    "enabled": True,
                    "policy": "certified_commit",
                    "engine_url": first,
                    "base_profile_json": profile(root / "tokenizer"),
                    "kv_events_endpoint": events,
                }
            },
        }
        async with process("-m", "llm_nimbus.manager") as daemon:
            client = ManagerClient()
            while not (runtime_dir() / "manager.sock").is_socket():
                assert daemon.returncode is None
                await asyncio.sleep(0.05)
            await reconcile(client, doc)
            await rolling(client, doc, pub, cloud)
            await inline_switch(client, first, cloud)
            async with gateway(first, cloud) as router:
                await restart(client, doc, router, False)
                assert not aborted
                await restart(client, doc, router, True)
                assert len(aborted) == 1 and aborted[0], aborted
                await crash(client, router)
                await check_binding(client, doc, second)
                await disable(client, doc, router)
    finally:
        await runner.cleanup()


async def main():
    logging.disable(logging.INFO)
    if sys.argv[1:2] == ["--old-worker"]:
        await old_worker(json.loads(sys.argv[2]), sys.argv[3])
        return
    if len(sys.argv) > 1:
        print(__doc__)
        return
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as folder,
        zmq.Context.instance().socket(zmq.PUB) as pub,
    ):
        root = Path(folder)
        os.environ.update(
            NIMBUS_RUNTIME_DIR=str(root / "run"),
            NIMBUS_TOKENIZER_ROOT=folder,
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_VERBOSITY="error",
        )
        async with asyncio.timeout(180):
            await run(root, pub)


if __name__ == "__main__":
    asyncio.run(main())
