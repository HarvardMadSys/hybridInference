"""The RouteWise example's runtime path: real sockets, real probe, no database."""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml
from fastapi.testclient import TestClient

from routing.routers import FixedRouter
from routing.routewise.candidates import QuotaSource
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving import extensions
from serving.admin import provider_quotas
from serving.config import app_config
from serving.config.settings import get_settings
from serving.schemas_admin import ProviderQuotaResult, ProviderQuotaUsage
from serving.servers.app import create_app
from tests.fixtures.model_catalog import register_models_file

_REPO_ROOT = Path(__file__).resolve().parents[4]
_EXAMPLE = _REPO_ROOT / "config" / "examples" / "models.routewise.json"
_QUOTA_EXAMPLE = _REPO_ROOT / "config" / "examples" / "models.routewise.quota.json"


def _example_model() -> dict:
    return yaml.safe_load(_EXAMPLE.read_text())["models"][0]


def _commented_reference_routes() -> list[dict]:
    return json.loads((_EXAMPLE.parent / "route-capacity-reference.json").read_text())


def _catalog_environment(path: Path) -> dict[str, str]:
    from tests.fixtures.application_documents import separate_secrets

    document, secrets = separate_secrets(yaml.safe_load(path.read_text()) or {}, "runtime-test")
    return {"MODEL_CATALOG": json.dumps(document), **secrets}


@functools.cache
def _example_fixture_module():
    spec = importlib.util.spec_from_file_location(
        "_example_fixture_server",
        _REPO_ROOT
        / "distributions"
        / "example"
        / "fixtures"
        / "fake-openai-provider"
        / "server.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _start_example_fixture(
    response_text: str,
    delay_ms: float,
    *,
    quota_limit: int | None = None,
    quota_used: int = 0,
):
    """Run the example's own provider fixture on a port the OS hands us.

    Port 0 and then `server_port`: reserving a port and releasing it before
    binding leaves a window in which a concurrent job -- four runner services
    share each CI host -- or even the next call in this same test can take it.
    Holding the listening socket from the start removes the window entirely.
    """
    module = _example_fixture_module()
    # Per-server subclass: the fixture keeps its settings on the handler class,
    # so two servers with different delays cannot share one handler.
    handler = type(
        f"_Handler{id(response_text):x}",
        (module.FakeHandler,),
        {"response_text": response_text, "ttft_delay_ms": delay_ms},
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.quota_state = (
        module.QuotaState(quota_limit, quota_used) if quota_limit is not None else None
    )
    server.daemon_threads = True
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    return server, int(server.server_port)


def _rebind_example_to(text: str, ports: list[int]) -> str:
    """Point the shipped example's upstreams at ports this process owns.

    The example hardcodes 18351/18352 because a reader copy-pasting ROUTING.md
    needs URLs that already work. A test cannot take those ports: four runner
    services share each CI host and `concurrency:` is keyed on the ref, so two
    unrelated pull requests can be running this file at the same moment.
    Binding them anyway would turn somebody else's CI red; skipping on a busy
    port would turn the guard off exactly there. So the test rewrites the URLs
    and asserts it rewrote precisely the lines it meant to -- the substitution
    tracks the shipped file, and a route that moves or is renamed is caught
    here rather than silently untested.
    """
    document = json.loads(text)
    routes = document["models"][0]["route"]
    assert len(routes) == len(ports)
    for route, port in zip(routes, ports, strict=True):
        assert urlparse(route["base_url"]).hostname == "127.0.0.1"
        route["base_url"] = f"http://127.0.0.1:{port}/v1"
    return json.dumps(document)


def _start_fixture_cli(
    script: Path, response_text: str, delay_ms: float | None, *, extra_args: tuple[str, ...] = ()
):
    """Launch the fixture the way ROUTING.md does, and wait for it to answer.

    Port 0 makes the OS choose; the fixture prints the address it bound, which
    is also how a reader would confirm it came up.
    """
    argv = [
        sys.executable,
        str(script),
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--response-text",
        response_text,
    ]
    if delay_ms is not None:
        argv += ["--ttft-delay-ms", str(delay_ms)]
    argv.extend(extra_args)
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    banner = process.stdout.readline()
    match = re.search(r"127\.0\.0\.1:(\d+)", banner)
    if match is None:  # pragma: no cover - the fixture failed to start
        process.terminate()
        raise RuntimeError(f"fixture did not announce its port: {banner!r}")
    return process, int(match.group(1))


@contextlib.contextmanager
def _example_providers(tmp_path: Path):
    """Start the two upstreams and yield an example config pointed at them."""
    routes = _example_model()["route"]
    assert len(routes) == 2, "the demo needs exactly two upstreams to choose between"
    for route in routes:
        parsed = urlparse(route["base_url"])
        assert parsed.hostname == "127.0.0.1", (
            f"the example must stay runnable with no account: {route['base_url']}"
        )

    servers, ports = [], []
    try:
        for text, delay in (("ROUTED_TO_PREMIUM", 0.0), ("ROUTED_TO_BUDGET", 250.0)):
            server, port = _start_example_fixture(text, delay)
            servers.append(server)
            ports.append(port)
        config = tmp_path / "models.routewise.bound.yaml"
        config.write_text(_rebind_example_to(_EXAMPLE.read_text(), ports))
        yield config
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


def _example_with_reference_routes_enabled(tmp_path: Path) -> Path:
    """The shipped example with its commented reference routes turned on.

    The extra routes are opt-in local fixtures. Uncomment them exactly as a
    reader would, so the registry and fetcher see the documented bindings.
    """
    import json

    data = json.loads(_EXAMPLE.read_text())
    data["models"][0]["route"].extend(
        json.loads((_EXAMPLE.parent / "route-capacity-reference.json").read_text())
    )
    path = tmp_path / "models.routewise.enabled.json"
    path.write_text(json.dumps(data))
    return path


@pytest.mark.unit
class TestRouteWiseExampleQuotaSourceChain:
    """The quota reference route, driven through everything but the vendor.

    The gateway ships no quota fetchers, so the chain this guards is: the
    example's route registers, RouteWise builds a quota pool for it, the pool's
    snapshot store resolves the route's `quota_source` through the fetcher
    registry, and a fetcher registered for that provider makes the pool ready.
    Only the fetcher is a stand-in: registry registration, `QuotaSource`,
    `_find_usage` and `QuotaPool` all run for real.
    """

    @pytest.fixture(autouse=True)
    def _isolated_registry(self):
        provider_quotas.reset_quota_fetchers()
        yield
        provider_quotas.reset_quota_fetchers()

    def _example_quota_pool(self, tmp_path, monkeypatch):
        route = next(r for r in _commented_reference_routes() if r["provider_type"] == "quota")
        source = QuotaSource.from_raw(route["quota_source"])
        daily_cap = int(route["quota"]["limit"])
        fixed = FixedRouter()
        register_models_file(fixed, _example_with_reference_routes_enabled(tmp_path))
        adapters = fixed.routes["routewise-demo"].adapters
        providers = {a.config.provider for a, _w in adapters}
        assert source.provider in providers, (
            f"no {source.provider!r} route registered from the example: {sorted(providers)}. "
            "The quota source must identify the same provider as its route."
        )

        # The router's own pools, not a hand-built stand-in: this is the object
        # that decides at route time whether the quota leg is eligible.
        router = RouteWiseRouter(
            route_table=fixed,
            config=RouteWiseConfig(),
            quota_fetcher_resolver=provider_quotas.resolve_serving_quota_fetcher,
        )
        pool_id = route["quota_pool"]
        assert pool_id in router.quota_pools, (
            f"the router built no quota pool for {pool_id!r}: {sorted(router.quota_pools)}"
        )
        pool = router.quota_pools[pool_id]
        assert pool.source == source, f"pool bound to {pool.source}, example documents {source}"
        assert pool.ready is False, "a pool cannot be ready before its first snapshot lands"
        return source, daily_cap, router, pool

    async def test_example_quota_route_reaches_a_ready_pool(self, tmp_path, monkeypatch):
        source, daily_cap, router, pool = self._example_quota_pool(tmp_path, monkeypatch)
        calls: list[tuple[object, object]] = []

        async def fetch(operational_store=None, services=None):
            calls.append((operational_store, services))
            return [
                ProviderQuotaResult(
                    name=source.provider,
                    display_name=source.provider.title(),
                    key_configured=True,
                    key_masked="Local simulation (no credentials)",
                    fetched_at=datetime.now(UTC),
                    ok=True,
                    error=None,
                    usages=[
                        ProviderQuotaUsage(
                            label=source.usage_label,
                            used=7,
                            limit=daily_cap,
                            unit=source.unit,
                            reset_at=None,
                        )
                    ],
                )
            ]

        provider_quotas.register_quota_fetcher(source.provider, source.provider.title(), fetch)
        store = router.quota_snapshots

        await store.refresh_once([source])

        assert calls == [(None, None)], (
            "the store must resolve the example's quota_source through the registry"
        )
        snapshot = store.get(source)
        assert snapshot is not None, (
            f"the example documents quota_source {(source.provider, source.usage_label, source.unit)}, "
            "but nothing in the fetcher's output matched it"
        )
        assert snapshot.limit == float(daily_cap)
        assert snapshot.used == 7.0
        assert pool.ready is True, (
            "the router's quota pool never became ready, so RouteWise would keep "
            "skipping this provider as unpriceable"
        )
        assert pool.remaining == daily_cap - 7

    async def test_example_quota_route_stays_unready_without_a_fetcher(self, tmp_path, monkeypatch):
        source, _daily_cap, router, pool = self._example_quota_pool(tmp_path, monkeypatch)
        store = router.quota_snapshots

        await store.refresh_once([source])

        assert store.get(source) is None
        assert pool.ready is False


_BOOT_QUOTA_EXAMPLE = """
import json, os, time

from fastapi.testclient import TestClient
from serving.servers.app import app

headers = {"Authorization": "Bearer local-quota-demo-only-not-for-production"}
expected = os.environ["QUOTA_EXAMPLE_EXPECT"]
answers = []
with TestClient(app) as client:
    quota_response = client.get("/admin/provider-quotas", headers=headers)
    assert quota_response.status_code == 200, quota_response.text
    cards = quota_response.json()["providers"]
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        response = client.post("/v1/chat/completions", json={
            "model": "quota-demo", "max_tokens": 8,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert response.status_code == 200, response.text
        answers.append(response.json()["choices"][0]["message"]["content"])
        if expected == "ROUTED_TO_QUOTA" and expected in answers:
            break
        if expected == "ROUTED_TO_FALLBACK" and len(answers) >= 5:
            break
        time.sleep(0.02)
    router = app.state.services.model_router_registry.get_router("quota-demo")
    pool = router.quota_pools["example-daily"]
    result = {"cards": cards, "ready": pool.ready,
              "remaining": pool.remaining, "answers": answers}
print(json.dumps(result))
"""


def _run_quota_example_in_process(
    monkeypatch: pytest.MonkeyPatch,
    env_overrides: dict[str, str],
    expected: str,
) -> dict:
    """Boot a fresh FastAPI app in-process with isolated extension/quota state."""
    headers = {"Authorization": "Bearer local-quota-demo-only-not-for-production"}
    with monkeypatch.context() as patch:
        for key, value in env_overrides.items():
            patch.setenv(key, value)
        for proxy_var in (
            "ALL_PROXY",
            "all_proxy",
            "HTTP_PROXY",
            "http_proxy",
            "HTTPS_PROXY",
            "https_proxy",
        ):
            patch.delenv(proxy_var, raising=False)
        patch.setattr(extensions, "_loaded_modules", set())
        provider_quotas.reset_quota_fetchers()
        get_settings.cache_clear()
        app_config.reset_state()
        try:
            app = create_app()
            answers = []
            with TestClient(app) as client:
                quota_response = client.get("/admin/provider-quotas", headers=headers)
                assert quota_response.status_code == 200, quota_response.text
                cards = quota_response.json()["providers"]
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    response = client.post(
                        "/v1/chat/completions",
                        json={
                            "model": "quota-demo",
                            "max_tokens": 8,
                            "messages": [{"role": "user", "content": "hi"}],
                        },
                    )
                    assert response.status_code == 200, response.text
                    answers.append(response.json()["choices"][0]["message"]["content"])
                    if expected == "ROUTED_TO_QUOTA" and expected in answers:
                        break
                    if expected == "ROUTED_TO_FALLBACK" and len(answers) >= 5:
                        break
                    time.sleep(0.02)
                router = app.state.services.model_router_registry.get_router("quota-demo")
                pool = router.quota_pools["example-daily"]
                return {
                    "cards": cards,
                    "ready": pool.ready,
                    "remaining": pool.remaining,
                    "answers": answers,
                }
        finally:
            provider_quotas.reset_quota_fetchers()
            get_settings.cache_clear()
            app_config.reset_state()


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["available", "exhausted", "unregistered", "unavailable"])
def test_neutral_quota_example_boots_and_routes(mode, tmp_path, monkeypatch):
    """Load the actual extension, query real HTTP usage, and serve a completion.

    The ``available`` mode boots both the provider fixture CLI and the gateway
    in subprocesses to pin the CLI flag and cold-boot ``BACKEND_EXTENSIONS``
    contract; the remaining modes run the same real HTTP providers and FastAPI
    lifespan in-process so all four modes run without redundant interpreter
    cold starts.
    """
    fixture = _REPO_ROOT / "distributions/example/fixtures/fake-openai-provider/server.py"
    processes = []
    servers = []
    try:
        fallback_server, fallback_port = _start_example_fixture("ROUTED_TO_FALLBACK", 20.0)
        servers.append(fallback_server)
        if mode == "available":
            quota_proc, quota_port = _start_fixture_cli(
                fixture,
                "ROUTED_TO_QUOTA",
                None,
                extra_args=("--quota-limit", "100", "--quota-used", "0"),
            )
            processes.append(quota_proc)
        else:
            quota_server, quota_port = _start_example_fixture(
                "ROUTED_TO_QUOTA",
                0.0,
                quota_limit=None if mode == "unavailable" else 100,
                quota_used=100 if mode == "exhausted" else 0,
            )
            servers.append(quota_server)

        document = yaml.safe_load(
            _rebind_example_to(_QUOTA_EXAMPLE.read_text(), [fallback_port, quota_port])
        )
        params = document["models"][0]["router_params"]
        params["quota_snapshot_refresh_interval_sec"] = 0.05
        params["routewise_probe_interval_sec"] = 0.05
        config = tmp_path / "quota-example.yaml"
        config.write_text(yaml.safe_dump(document, sort_keys=False))
        expected = "ROUTED_TO_QUOTA" if mode == "available" else "ROUTED_TO_FALLBACK"
        env_overrides = {
            **_catalog_environment(config),
            "BACKEND_EXTENSIONS": (
                "" if mode == "unregistered" else "distributions.example.quota_extension"
            ),
            "EXAMPLE_QUOTA_BASE_URL": f"http://127.0.0.1:{quota_port}",
            "DB_ENABLED": "false",
            "USER_AUTH_ENABLED": "false",
            "ADMIN_TOKEN": "local-quota-demo-only-not-for-production",
            "JWT_SECRET_KEY": "local-quota-demo-signing-secret-not-for-production",
            "PYTHON_DOTENV_DISABLED": "1",
            "QUOTA_EXAMPLE_EXPECT": expected,
            "NO_PROXY": "*",
            "no_proxy": "*",
        }
        if mode == "available":
            env = {
                **os.environ,
                "PYTHONPATH": os.pathsep.join((str(_REPO_ROOT / "apps/backend"), str(_REPO_ROOT))),
                **env_overrides,
            }
            proc = subprocess.run(
                [sys.executable, "-c", _BOOT_QUOTA_EXAMPLE],
                cwd=_REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            assert proc.returncode == 0, proc.stdout[-2500:] + proc.stderr[-3500:]
            result = json.loads(proc.stdout.strip().splitlines()[-1])
        else:
            result = _run_quota_example_in_process(monkeypatch, env_overrides, expected)
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for process in processes:
            process.terminate()
            process.wait(timeout=10)

    if mode == "available":
        assert expected in result["answers"], result
        assert result["ready"] is True
        assert result["remaining"] > 0
    else:
        assert result["answers"] == [expected] * 5, result
        assert result["ready"] is (mode == "exhausted")
    if mode == "unregistered":
        assert result["cards"] == []
    else:
        card = result["cards"][0]
        assert card["name"] == "example_quota"
        assert card["ok"] is (mode != "unavailable")
        if mode == "unavailable":
            assert card["usages"] == []
        else:
            usage = card["usages"][0]
            assert usage["label"] == "Daily requests"
            assert usage["unit"] == "requests"
            assert usage["limit"] == 100
            assert usage["reset_at"] is not None
            if mode == "exhausted":
                assert usage["used"] == 100
                assert result["remaining"] == 0


# Booted in a subprocess so each budget_alpha gets a genuinely fresh process:
# latency profiles, probe tasks and router state are all process-local, so an
# in-process second boot would inherit the first one's measurements and prove
# nothing about the restart ROUTING.md tells the reader to perform.
_BOOT_AND_ASK = """
import json, os, sys, time
from collections import Counter

from fastapi.testclient import TestClient

from serving.servers.app import app

expect = os.environ["DEMO_EXPECT"]
settle = int(os.environ["DEMO_SETTLE_REQUESTS"])
deadline = time.monotonic() + float(os.environ["DEMO_DEADLINE_SEC"])
error = None


def ask(client):
    response = client.post(
        "/v1/chat/completions",
        json={"model": "routewise-demo", "messages": [{"role": "user", "content": "hi"}]},
    )
    if response.status_code != 200:
        return None, f"completion {response.status_code}: {response.text[:200]}"
    return response.json()["choices"][0]["message"]["content"], None


def all_endpoints_probed():
    services = getattr(app.state, "services", None)
    if services is None:
        return False
    router = None
    live_table = getattr(services, "live_routing_table", None)
    if live_table is not None:
        bundle = live_table.resolve("routewise-demo")
        if bundle is not None:
            router = bundle.router
    if router is None:
        registry = getattr(services, "model_router_registry", None)
        if registry is not None:
            router = registry.get_router("routewise-demo")
    if router is None or not getattr(router, "_endpoint_adapter", None):
        return False
    now = time.time()
    profiles = getattr(router, "_latency_profiles", {})
    return all(
        (prof := profiles.get(ep)) is not None and prof.total_count(now) > 0
        for ep in router._endpoint_adapter
    )


# TestClient as a context manager runs the real lifespan: bootstrap builds the
# routers, starts them, and the RouteWise probe loop begins polling upstreams.
with TestClient(app) as client:
    models = client.get("/v1/models")
    if models.status_code != 200 or not models.json().get("data"):
        print(json.dumps({"settled": None, "error": f"/v1/models {models.status_code}"}))
        sys.exit(0)

    # Before the first full probe cycle completes across every endpoint,
    # unprofiled endpoints carry the 5s fallback and cost breaks ties; wait for
    # all endpoints to be probed and for the expected winner to surface rather
    # than starting the stability batch mid-probe.
    seen = None
    while time.monotonic() < deadline:
        if all_endpoints_probed():
            seen, error = ask(client)
            if seen == expect:
                break
        time.sleep(0.1)

    # Then require the choice to be STABLE. One sighting proves nothing: a mixed
    # policy lands on both providers, so a single hit passes at any alpha.
    counts = Counter()
    for _ in range(settle):
        served, error = ask(client)
        if error:
            break
        counts[served] += 1

print(json.dumps({"settled": dict(counts), "first_seen": seen, "error": error}))
"""


def _boot_and_ask(
    config: Path, expect: str, deadline_sec: float = 25.0, settle_requests: int = 8
) -> dict:
    """Boot the real app against `config` and report where a batch of requests went."""
    env = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT / "apps" / "backend"),
        **_catalog_environment(config),
        "DB_ENABLED": "false",
        "USER_AUTH_ENABLED": "false",
        "DEMO_EXPECT": expect,
        "DEMO_DEADLINE_SEC": str(deadline_sec),
        "DEMO_SETTLE_REQUESTS": str(settle_requests),
        # A loopback test must not be routed through an ambient proxy.
        "NO_PROXY": "*",
        "no_proxy": "*",
    }
    for proxy_var in (
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
    ):
        env.pop(proxy_var, None)
    proc = subprocess.run(
        [sys.executable, "-c", _BOOT_AND_ASK],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
        env=env,
        timeout=deadline_sec + 60,
    )
    assert proc.returncode == 0, f"boot failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-3000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _example_with_alpha(source: Path, tmp_path: Path, alpha: float, probe_interval: float) -> Path:
    """`source` with budget_alpha and the probe interval set, and verified set.

    Written through the YAML rather than by text substitution: a `str.replace`
    that misses -- because the shipped default moved -- leaves both variants
    identical, and a mixed-alpha policy still lands on each provider often
    enough to satisfy a test that only looks for one hit. The interval is
    shortened so the suite does not sit through the deployment default; the
    shipped value is asserted separately.
    """
    document = yaml.safe_load(source.read_text())
    params = document["models"][0]["router_params"]
    params["budget_alpha"] = alpha
    params["routewise_probe_interval_sec"] = probe_interval

    path = tmp_path / f"models.alpha{alpha}.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False))

    written = yaml.safe_load(path.read_text())["models"][0]["router_params"]
    assert written["budget_alpha"] == alpha, written
    assert written["routewise_probe_interval_sec"] == probe_interval, written
    assert written["routewise_probe_enabled"] is True, (
        "the rendered config must keep probing on, or alpha cannot matter"
    )
    return path


def _assert_settled_on(result: dict, expected: str, *, alpha: float) -> None:
    """Every settled request must have gone to one provider, not merely some."""
    assert result["error"] is None, result["error"]
    settled = result["settled"] or {}
    assert settled, f"no settled requests at budget_alpha={alpha}: {result}"
    assert set(settled) == {expected}, (
        f"budget_alpha={alpha} should serve every request from {expected}, but the "
        f"settled batch split {settled}. A mixture means the budget sits between "
        "the two providers rather than pinned to one end."
    )


@pytest.mark.integration
class TestRouteWiseExampleProbeLifecycle:
    """ROUTING.md's demo, run the way ROUTING.md tells a reader to run it.

    Not `run_probe_once` and a private selector: the real app boots through its
    own lifespan, the background probe loop it starts is the only thing that
    can measure the upstreams, and the answer is read off an HTTP completion.
    A broken probe task, a lost fixture delay, a database requirement or a
    dispatch regression all turn this red.
    """

    def test_shipped_example_matches_what_the_readme_promises(self):
        """The behavioural test sets alpha itself, so the default needs its own guard."""
        params = _example_model()["router_params"]
        assert params["budget_alpha"] == 0.0, (
            "ROUTING.md tells the reader the example ships budget_alpha: 0.0 and that "
            f"every reply is ROUTED_TO_BUDGET; the example says {params['budget_alpha']}"
        )
        assert params["routewise_probe_enabled"] is True
        assert params["routewise_probe_idle_only"] is False
        assert 0 < float(params["routewise_probe_interval_sec"]) <= 30.0

    def test_routing_guide_runs_this_example(self):
        """ROUTING.md's commands name this file, these ports and these replies."""
        guide = (_REPO_ROOT / "ROUTING.md").read_text()
        for promise in (
            'MODEL_CATALOG="$(cat config/examples/models.routewise.json)"',
            "--port 18351 --response-text ROUTED_TO_PREMIUM",
            "--port 18352 --response-text ROUTED_TO_BUDGET",
            "`budget_alpha: 0.0`, so every reply is `ROUTED_TO_BUDGET`",
            '"model": "routewise-demo"',
        ):
            assert promise in guide, f"ROUTING.md no longer says {promise!r}"

    def test_alpha_zero_serves_budget_and_a_restart_at_one_serves_premium(self, tmp_path):
        with _example_providers(tmp_path) as bound:
            cheap_cfg = _example_with_alpha(bound, tmp_path, 0.0, probe_interval=0.5)
            fast_cfg = _example_with_alpha(bound, tmp_path, 1.0, probe_interval=0.5)
            # Two separate processes: neither shares measurements with the other.
            with ThreadPoolExecutor(max_workers=2) as pool:
                cheap_future = pool.submit(_boot_and_ask, cheap_cfg, "ROUTED_TO_BUDGET")
                fast_future = pool.submit(_boot_and_ask, fast_cfg, "ROUTED_TO_PREMIUM")
                cheap = cheap_future.result()
                fast = fast_future.result()
            _assert_settled_on(cheap, "ROUTED_TO_BUDGET", alpha=0.0)
            _assert_settled_on(fast, "ROUTED_TO_PREMIUM", alpha=1.0)


@pytest.mark.integration
class TestExampleFixtureLatencyContract:
    """The fixture's `--ttft-delay-ms` is what makes the demo demonstrate anything.

    Asserted directly rather than through RouteWise: with no delay the two
    upstreams differ only by jitter, and the routing test can still pick the
    faster one by luck. That would leave a silently pointless demo behind a
    green suite.
    """

    def test_ttft_delay_actually_delays_the_first_byte(self):
        """Driven through the CLI ROUTING.md tells the reader to type.

        Setting the handler attribute in-process would leave `--ttft-delay-ms`
        itself — the argparse wiring and the class assignment behind it —
        untested, and that flag is the public surface here.
        """
        import urllib.request

        delay_ms = 120.0
        fixture = (
            _REPO_ROOT
            / "distributions"
            / "example"
            / "fixtures"
            / "fake-openai-provider"
            / "server.py"
        )
        immediate, fast_port = _start_fixture_cli(fixture, "IMMEDIATE", None)
        delayed, slow_port = _start_fixture_cli(fixture, "DELAYED", delay_ms)
        try:

            def _timed(port: int) -> float:
                body = json.dumps(
                    {"model": "example-upstream", "messages": [{"role": "user", "content": "hi"}]}
                ).encode()
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/chat/completions",
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                started = time.monotonic()
                with urllib.request.urlopen(request, timeout=10) as response:
                    response.read()
                return (time.monotonic() - started) * 1000.0

            fast_ms = _timed(fast_port)
            slow_ms = _timed(slow_port)
        finally:
            for process in (immediate, delayed):
                process.terminate()
                process.wait(timeout=10)

        assert slow_ms - fast_ms > delay_ms * 0.5, (
            f"--ttft-delay-ms is not delaying the response: {fast_ms:.0f} ms vs "
            f"{slow_ms:.0f} ms. The RouteWise example's two upstreams would then "
            "differ only by jitter, and its cost/latency demo would prove nothing."
        )
