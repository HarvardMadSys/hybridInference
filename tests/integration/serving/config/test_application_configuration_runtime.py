"""Two real gateway processes: empty setup, Admin configuration, streaming and convergence."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.fixtures import migrations as mig, postgres

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def gateway_sockets():
    """Keep both TCP ports bound in the parent, including between worker generations."""
    with socket.socket() as first, socket.socket() as second:
        for listener in (first, second):
            listener.bind(("127.0.0.1", 0))
        yield first, second


def _startup_phase(log_path):
    # Logs can contain setup codes and connection strings. Only emit known milestones.
    with log_path.open("rb") as log:
        log.seek(max(0, log.seek(0, os.SEEK_END) - 8192))
        tail = log.read(8192)
    for phase in (
        "Application startup failed",
        "Traceback",
        "Application startup complete",
        "Waiting for application startup",
        "Started server process",
    ):
        if phase.encode() in tail:
            return phase
    return "no startup marker"


async def _ready(client, process, log_path, *, timeout=20):
    last = "no response"

    async def probe():
        nonlocal last
        while process.returncode is None:
            try:
                response = await client.get("/health/ready", timeout=2)
                last = f"HTTP {response.status_code}"
                if response.status_code == 200:
                    return
            except httpx.HTTPError as exc:
                last = type(exc).__name__
            await asyncio.sleep(0.1)

    # The parent's socket can still accept connections after its worker exits.
    async with asyncio.TaskGroup() as group:
        ready = group.create_task(probe())
        exited = group.create_task(process.wait())
        done, pending = await asyncio.wait(
            (ready, exited), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
    if process.returncode is not None:
        reason = f"exited with code {process.returncode}"
    elif ready in done:
        return
    else:
        reason = f"timed out after {timeout}s"
    phase = await asyncio.to_thread(_startup_phase, log_path)
    raise AssertionError(
        f"{log_path.stem} (pid={process.pid}, port={client.base_url.port}) {reason} "
        f"before readiness; /health/ready: {last}; {phase}"
    )


@pytest.mark.parametrize(
    ("exit_code", "last_line", "phase"),
    [
        (3, "Application startup failed.", "Application startup failed"),
        (1, "RuntimeError: private", "Traceback"),
        (None, "Application startup failed.", "Application startup failed"),
    ],
    ids=["startup-failure", "uncaught-exception", "timeout"],
)
async def test_readiness_failure_reports_progress_without_credentials(
    tmp_path, exit_code, last_line, phase
):
    log = tmp_path / "gateway-1-2.log"
    log.write_text(
        "Started server process\nWaiting for application startup\n"
        f"Traceback (most recent call last): password=private\n{last_line}\n"
    )
    exited = asyncio.Event()
    process = SimpleNamespace(pid=42, returncode=None, wait=exited.wait)

    def probe(request):
        if exit_code is not None:
            process.returncode = exit_code
            exited.set()
        return httpx.Response(503, text="private")

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8001", transport=httpx.MockTransport(probe)
    ) as client:
        with pytest.raises(AssertionError) as failure:
            await _ready(client, process, log, timeout=0 if exit_code is None else 20)
    message = str(failure.value)
    if exit_code is None:
        assert "timed out" in message
    else:
        assert f"exited with code {exit_code}" in message and "HTTP 503" in message
    assert "gateway-1-2" in message and "port=8001" in message
    assert message.endswith(phase)
    assert "private" not in message


async def _stop(process):
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                process.kill()
                await process.wait()
                raise


@pytest.mark.dbtest
@pytest.mark.timeout(150)
async def test_database_configuration_across_real_processes(tmp_path, gateway_sockets):
    held = threading.Event()
    release = threading.Event()
    revocation_probes = []
    # The credential of every request the upstreams receive, in order.
    upstream_credentials = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = body["model"]
            upstream_credentials.append(self.headers.get("Authorization"))
            if body["messages"][-1]["content"] in ("disabled-probe", "deleted-probe"):
                revocation_probes.append(model)
            if body["messages"][-1]["content"] == "hold":
                held.set()
                release.wait(30)
            self.send_response(200)
            if body.get("stream"):
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {
                    "id": "local-smoke",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": {"content": model}, "finish_reason": None}],
                }
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode())
            else:
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "id": "local-smoke",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": model},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 2,
                                "completion_tokens": 2,
                                "total_tokens": 4,
                            },
                        }
                    ).encode()
                )

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    # A second upstream, so a route added to a model gets an endpoint of its own.
    second_upstream = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=second_upstream.serve_forever, daemon=True).start()
    processes = {}
    launches = count()
    ports = [listener.getsockname()[1] for listener in gateway_sockets]
    async with mig.migrated_database() as database:
        try:
            env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
            env.update(
                {
                    "PYTHONPATH": str(ROOT / "apps/backend"),
                    **postgres.target().app_env(),
                    "DB_NAME": database,
                    "DB_ENABLED": "true",
                    "USER_AUTH_ENABLED": "true",
                    "SIGNUP_ENABLED": "false",
                    "SIGNUP_REQUIRE_EMAIL_VERIFICATION": "false",
                    "SIGNUP_ADMIN_NOTIFY_ENABLED": "false",
                    "COOKIE_SECURE": "false",
                }
            )

            async def start(index, client, previous_root=None):
                log_path = tmp_path / f"gateway-{index}-{next(launches)}.log"
                # Accelerate the existing, injectable poll interval for this
                # acceptance test; production retains its ten-second default.
                code = (
                    "from serving.config import routing_sync; "
                    "from functools import partial; "
                    "routing_sync.RoutingSynchronizer=partial(routing_sync.RoutingSynchronizer,interval=0.1); "
                )
                process_env = env
                if previous_root is not None:
                    previous = Path(previous_root).resolve()
                    process_env = {**env, "PYTHONPATH": str(previous / "apps/backend")}
                    code = (
                        "import serving.servers.bootstrap as bootstrap; "
                        f"assert bootstrap.__file__.startswith({str(previous)!r}); "
                    )
                listener = gateway_sockets[index]
                fd = listener.fileno()
                # Uvicorn's fd= reconstructs a Unix-domain socket. Pass the TCP socket
                # explicitly; Windows shares sockets by child PID instead of pass_fds.
                inherited = (
                    "socket.fromshare(sys.stdin.buffer.read())"
                    if os.name == "nt"
                    else f"socket.socket(fileno={fd})"
                )
                code += (
                    "import socket, sys, uvicorn; "
                    "config=uvicorn.Config('serving.servers.app:app',proxy_headers=False); "
                    f"uvicorn.Server(config).run(sockets=[{inherited}])"
                )
                with log_path.open("wb") as log:
                    process = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        code,
                        cwd=ROOT,
                        env=process_env,
                        stdout=log,
                        stderr=log,
                        pass_fds=() if os.name == "nt" else (fd,),
                        stdin=asyncio.subprocess.PIPE if os.name == "nt" else None,
                    )
                processes[index] = process
                if os.name == "nt":
                    process.stdin.write(listener.share(process.pid))
                    process.stdin.close()
                await _ready(client, process, log_path)

            async def start_both():
                async with asyncio.TaskGroup() as group:
                    group.create_task(start(0, first))
                    group.create_task(start(1, second))

            async with (
                httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ports[0]}", timeout=20, trust_env=False
                ) as first,
                httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{ports[1]}", timeout=20, trust_env=False
                ) as second,
            ):
                await start_both()
                assert (await first.get("/v1/models")).json()["data"] == []
                assert (await first.get("/site-config")).json()["configuration"][
                    "incomplete"
                ] is True
                async with mig.connected(database) as conn:
                    code = await conn.fetchval(
                        "SELECT value FROM site_settings WHERE key='setup_code'"
                    )
                password = "Local-runtime-acceptance-password-42"
                setup = await first.post(
                    "/auth/setup/admin",
                    json={"setup_code": code, "login_name": "local-operator", "password": password},
                )
                assert setup.status_code == 200, setup.text
                auth = {"Authorization": "Bearer " + setup.json()["access_token"]}
                base_url = f"http://127.0.0.1:{upstream.server_port}/v1"
                catalog = {
                    "models": [
                        {
                            "id": strategy + "-chat",
                            "name": strategy,
                            "provider": "openai_compat",
                            "provider_model_id": "before",
                            "base_url": base_url,
                            "api_key": "${LOCAL_UPSTREAM_KEY}",
                            "required_role": "admin",
                            "router": strategy,
                            **(
                                {
                                    "router_params": {
                                        "budget_alpha": 0,
                                        "routewise_probe_enabled": False,
                                    }
                                }
                                if strategy == "routewise"
                                else {}
                            ),
                            "route": [
                                {"kind": "openai_compat", "provider_type": "on_demand", "weight": 1}
                            ],
                        }
                        for strategy in ("fixed", "routewise")
                    ]
                }
                saved = await first.patch(
                    "/admin/config",
                    headers=auth,
                    json={
                        "values": {
                            "MODEL_CATALOG": json.dumps(catalog),
                            "LOCAL_UPSTREAM_KEY": "local-upstream-test-key",
                        },
                        "secrets": {"LOCAL_UPSTREAM_KEY": True},
                        "password": password,
                    },
                )
                assert saved.status_code == 200, saved.text
                assert "MODEL_CATALOG" in saved.json()["pending_restart"]
                # Apply the explicitly marked catalog restart in both workers.
                await asyncio.gather(*(_stop(process) for process in processes.values()))
                await start_both()
                key = await first.post("/user/api-keys", headers=auth, json={})
                assert key.status_code == 201, key.text
                inference_auth = {"Authorization": "Bearer " + key.json()["api_key"]}
                provider_key = await first.post(
                    "/admin/provider-keys",
                    headers=auth,
                    json={
                        "provider": "openai_compat",
                        "api_key": "runtime-provider-test-key",
                        "label": "local runtime",
                    },
                )
                assert provider_key.status_code == 201, provider_key.text
                provider_key_id = provider_key.json()["key"]["id"]
                created = await first.post(
                    "/admin/routing/provider-route-models",
                    headers=auth,
                    json={
                        "model_id": "runtime-chat",
                        "strategy": "routewise",
                        "required_role": "admin",
                        "route_type": "on_demand",
                        "upstream_provider": "openai_compat",
                        "base_url": base_url,
                        "provider_model_id": "before",
                        "api_key_id": provider_key_id,
                        "pricing": {"prompt": "0", "completion": "0"},
                        "capabilities": {
                            "context_length": 8192,
                            "max_output_length": 4096,
                            "input_modalities": ["text"],
                            "supports_tools": False,
                        },
                    },
                )
                assert created.status_code == 200, created.text
                deadline = time.monotonic() + 10
                while True:
                    observed = await second.post(
                        "/v1/chat/completions",
                        headers=inference_auth,
                        json={
                            "model": "runtime-chat",
                            "messages": [{"role": "user", "content": "ready"}],
                            "max_tokens": 4,
                        },
                    )
                    if observed.status_code == 200:
                        break
                    assert time.monotonic() < deadline, observed.text
                    await asyncio.sleep(0.1)
                for strategy in ("fixed", "routewise", "runtime"):
                    model = strategy + "-chat"
                    held.clear()
                    release.clear()
                    pending = asyncio.create_task(
                        second.post(
                            "/v1/chat/completions",
                            headers=inference_auth,
                            json={
                                "model": model,
                                "messages": [{"role": "user", "content": "hold"}],
                                "stream": True,
                                "max_tokens": 4,
                            },
                        )
                    )
                    try:
                        assert await asyncio.to_thread(held.wait, 10), (
                            "inference did not reach the local provider"
                        )
                        listed = await first.get(
                            f"/admin/routing/provider-routes/{model}", headers=auth
                        )
                        route_id = listed.json()["routes"][0]["route_id"]
                        if strategy == "runtime":
                            edited = await first.patch(
                                f"/admin/routing/provider-route-candidates/{model}/{route_id}",
                                headers=auth,
                                json={
                                    "upstream_provider": "openai_compat",
                                    "base_url": base_url,
                                    "provider_model_id": "after",
                                    "api_key_id": provider_key_id,
                                },
                            )
                        else:
                            edited = await first.put(
                                f"/admin/routing/provider-routes/{model}/{route_id}",
                                headers=auth,
                                json={
                                    "upstream_provider": "openai_compat",
                                    "base_url": base_url,
                                    "provider_model_id": "after",
                                },
                            )
                        assert edited.status_code == 200, edited.text
                        deadline = time.monotonic() + 10
                        while True:
                            response = await second.post(
                                "/v1/chat/completions",
                                headers=inference_auth,
                                json={
                                    "model": model,
                                    "messages": [{"role": "user", "content": "new"}],
                                    "max_tokens": 4,
                                },
                            )
                            if (
                                response.status_code == 200
                                and response.json()["choices"][0]["message"]["content"] == "after"
                            ):
                                break
                            assert time.monotonic() < deadline, response.text
                            await asyncio.sleep(0.1)
                    finally:
                        release.set()
                    streamed = await pending
                    assert streamed.status_code == 200
                    stream_contents = [
                        (json.loads(line[6:]).get("choices") or [{}])[0]
                        .get("delta", {})
                        .get("content")
                        for line in streamed.text.splitlines()
                        if line.startswith("data: ") and line != "data: [DONE]"
                    ]
                    assert "before" in stream_contents, streamed.text
                ordinary = await first.get("/admin/config/backup", headers=auth)
                assert "local-upstream-test-key" not in ordinary.text
                full = await first.post(
                    "/admin/config/backup",
                    headers=auth,
                    json={"include_secrets": True, "password": password},
                )
                assert full.status_code == 200, full.text
                assert any(
                    row["key"] == "MODEL_CATALOG" and row["value"]
                    for row in full.json()["app_config"]
                )
                preview = await first.post(
                    "/admin/config/restore/preview", headers=auth, json=full.json()
                )
                assert preview.status_code == 200, preview.text
                restored = await first.post(
                    "/admin/config/restore",
                    headers=auth,
                    json={
                        **full.json(),
                        "password": password,
                        "confirm_security_changes": preview.json()["security_changes"],
                    },
                )
                assert restored.status_code == 200, restored.text

                async def runtime_response(message):
                    return await second.post(
                        "/v1/chat/completions",
                        headers=inference_auth,
                        json={
                            "model": "runtime-chat",
                            "messages": [{"role": "user", "content": message}],
                            "max_tokens": 4,
                        },
                    )

                async def await_runtime_availability(message, *, available):
                    deadline = time.monotonic() + 10
                    while True:
                        response = await runtime_response(message)
                        if (response.status_code == 200) == available:
                            return
                        assert time.monotonic() < deadline, response.text
                        await asyncio.sleep(0.1)

                # Revocation on one worker must reach the other worker's
                # existing pinned adapter; an acknowledged refresh cannot leave
                # a deleted/disabled credential capable of upstream I/O.
                disabled = await first.post(
                    f"/admin/provider-keys/{provider_key_id}/disable", headers=auth
                )
                assert disabled.status_code == 200, disabled.text
                await await_runtime_availability("disabled-probe", available=False)
                before = len(revocation_probes)
                assert (await runtime_response("disabled-probe")).status_code != 200
                assert len(revocation_probes) == before
                enabled = await first.post(
                    f"/admin/provider-keys/{provider_key_id}/enable", headers=auth
                )
                assert enabled.status_code == 200, enabled.text
                await await_runtime_availability("reenabled-probe", available=True)
                deleted = await first.delete(
                    f"/admin/provider-keys/{provider_key_id}", headers=auth
                )
                assert deleted.status_code == 200, deleted.text
                await await_runtime_availability("deleted-probe", available=False)
                before = len(revocation_probes)
                assert (await runtime_response("deleted-probe")).status_code != 200
                assert len(revocation_probes) == before

                # The runtime route keeps pinning the deleted key. A route added to
                # its model, a restarted process and a revocation made afterwards
                # still reach every process: a route that cannot be built holds
                # back neither its model nor the credential state.
                second_key = await first.post(
                    "/admin/provider-keys",
                    headers=auth,
                    json={
                        "provider": "openai_compat",
                        "api_key": "runtime-provider-second-key",
                        "label": "second",
                    },
                )
                assert second_key.status_code == 201, second_key.text
                second_key_id = second_key.json()["key"]["id"]
                second_route = {
                    "route_type": "on_demand",
                    "upstream_provider": "openai_compat",
                    "base_url": f"http://127.0.0.1:{second_upstream.server_port}/v1",
                    "provider_model_id": "second",
                    "api_key_id": second_key_id,
                    "capabilities": {
                        "context_length": 8192,
                        "max_output_length": 4096,
                        "input_modalities": ["text"],
                        "supports_tools": False,
                    },
                }
                # Another port on the same host is somewhere the provider's
                # keys do not go yet: the administrator is asked to confirm,
                # and the save is sent again with the password, as the console
                # does.
                asked = await first.post(
                    "/admin/routing/provider-route-candidates/runtime-chat",
                    headers=auth,
                    json=second_route,
                )
                assert asked.status_code == 403, asked.text
                assert asked.json()["error_code"] == "ADMIN_CONFIRMATION_REQUIRED"
                added = await first.post(
                    "/admin/routing/provider-route-candidates/runtime-chat",
                    headers=auth,
                    json={**second_route, "password": password},
                )
                assert added.status_code == 200, added.text

                async def chat(client, model, message):
                    return await client.post(
                        "/v1/chat/completions",
                        headers=inference_auth,
                        json={
                            "model": model,
                            "messages": [{"role": "user", "content": message}],
                            "max_tokens": 4,
                        },
                    )

                async def await_served(client, model, content):
                    deadline = time.monotonic() + 10
                    while True:
                        response = await chat(client, model, "served")
                        if (
                            response.status_code == 200
                            and response.json()["choices"][0]["message"]["content"] == content
                        ):
                            return
                        assert time.monotonic() < deadline, response.text
                        await asyncio.sleep(0.1)

                async def await_routing_applied(client):
                    # What the process reports: every stored change applied,
                    # none left failing.
                    deadline = time.monotonic() + 20
                    while True:
                        status = (await client.get("/admin/config/live", headers=auth)).json()
                        group = next(
                            group
                            for group in status["groups"]
                            if group["name"] == "routing.runtime"
                        )
                        report = next(
                            (
                                instance["status"] or {}
                                for instance in group["instances"]
                                if instance["instance_id"] == status["this_instance"]
                            ),
                            {},
                        )
                        if (
                            report.get("state") == "applied"
                            and report.get("reconciled_revision") == group["version"]["revision"]
                        ):
                            return
                        assert time.monotonic() < deadline, report
                        await asyncio.sleep(0.2)

                await await_served(second, "runtime-chat", "second")
                await _stop(processes[1])
                await start(1, second)
                await await_served(second, "runtime-chat", "second")
                for client in (first, second):
                    await await_routing_applied(client)
                disabled = await first.post(
                    f"/admin/provider-keys/{second_key_id}/disable", headers=auth
                )
                assert disabled.status_code == 200, disabled.text
                for client in (first, second):
                    deadline = time.monotonic() + 10
                    while (await chat(client, "runtime-chat", "revoked")).status_code == 200:
                        assert time.monotonic() < deadline
                        await asyncio.sleep(0.1)
                sent = len(upstream_credentials)
                for client in (first, second):
                    for model in ("fixed-chat", "routewise-chat", "runtime-chat"):
                        for _ in range(3):
                            await chat(client, model, "after-revocation")
                assert len(upstream_credentials) > sent
                assert "Bearer runtime-provider-second-key" not in upstream_credentials[sent:]
                for client in (first, second):
                    await await_routing_applied(client)
                previous_root = os.environ.get("PREVIOUS_GATEWAY_SOURCE")
                if previous_root:
                    await _stop(processes[1])
                    await start(1, second, previous_root=previous_root)
                    for model in ("fixed-chat", "routewise-chat"):
                        response = await second.post(
                            "/v1/chat/completions",
                            headers=inference_auth,
                            json={
                                "model": model,
                                "messages": [{"role": "user", "content": "old-image"}],
                                "max_tokens": 4,
                            },
                        )
                        assert response.status_code == 200, response.text
                        assert response.json()["choices"][0]["message"]["content"] == "after"

        finally:
            release.set()
            for process in processes.values():
                with contextlib.suppress(TimeoutError):
                    await _stop(process)
            for server in (upstream, second_upstream):
                await asyncio.to_thread(server.shutdown)
                server.server_close()
