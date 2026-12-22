"""The backend must import (and wire routers) without the RouteWise package.

RouteWise is a required dependency, so this never happens in a correct
install. The contract exists so that a partial install degrades to a clear
configuration error instead of an import crash at boot.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]

# Blocks the *external* llm_routewise distribution only; the in-repo
# routing.routewise wrappers then fail organically through their own imports,
# exactly as they would in an environment missing the dependency.
_SCRIPT = """
import asyncio
import sys
from unittest.mock import AsyncMock


class _BlockRouteWise:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "llm_routewise" or fullname.startswith("llm_routewise."):
            raise ImportError("blocked: llm_routewise package")
        return None


sys.meta_path.insert(0, _BlockRouteWise())

import serving.servers.bootstrap  # noqa: F401  (boot path must import)
from serving.servers.routers.admin import router as admin_router  # noqa: F401
from serving.servers.routewise_compat import ROUTEWISE_AVAILABLE, RouteWiseRouter
from serving.servers.routewise_compat import model_routewise_setting_keys, routewise_router_for

assert ROUTEWISE_AVAILABLE is False
assert not isinstance(object(), RouteWiseRouter)
assert model_routewise_setting_keys("any-model") == ()
assert routewise_router_for(object()) is None

from routing.model_router_registry import ModelRouterRegistry
from routing.routers import FixedRouter
from routing.strategies import build_router
from serving.adapters import ModelConfig, OpenAICompatAdapter
from serving.adapters.upstream_limiter import EngineDeclined

params = {"cloud_ttft": {"fixed_ms": 100, "per_input_token_ms": 0}}
for name, config in (("routewise", {}), ("nimbus", {**params, "routewise": {}})):
    try:
        build_router(name, config)
    except ValueError as exc:
        assert "llm-routewise" in str(exc)
    else:
        raise SystemExit(f"{name} built a RouteWise router without the package")


async def offload():
    fixed = FixedRouter()
    local = OpenAICompatAdapter(ModelConfig(
        id="m", name="m", provider="engine", endpoint_id="local",
        base_url="http://localhost:18000/v1", admission="nimbus",
        deployment_type="self_hosted", admission_lease_socket="/run/nimbus/test.sock",
    ))
    cloud = OpenAICompatAdapter(ModelConfig(
        id="m", name="m", provider="cloud", endpoint_id="remote",
        base_url="https://cloud.example/v1",
    ))
    local.chat_completion = AsyncMock(side_effect=EngineDeclined("declined_at_cutoff"))
    cloud.chat_completion = AsyncMock(return_value=cloud.format_response(content="ok", model="m"))
    fixed.register_route("m", [(local, 1.0), (cloud, 1.0)])
    registry = ModelRouterRegistry(
        {"m": {"router": "nimbus", "router_params": params}},
        shared_fixed_router=fixed, alias_to_model={"alias": "m"},
    )
    assert not registry.nimbus_uses_routewise("alias")
    assert registry.get_configured_routewise_params("alias") == {}
    owner = build_router("nimbus", params)
    owner.attach_route_table(fixed, model_scope={"m"})
    assert owner.cloud_routewise_router is None
    assert await owner.start()
    try:
        result = await owner.chat_completion("m", [{"role": "user", "content": "hi"}])
        assert result["_routing"]["endpoint_id"] == "remote"
        assert result["_routing"]["offload"] == "declined_at_cutoff"
        assert "routewise" not in result["_routing"]
        local.chat_completion.assert_awaited_once()
        cloud.chat_completion.assert_awaited_once()
    finally:
        assert await owner.stop()


asyncio.run(offload())

print("NEUTRAL_IMPORT_OK")
"""


def test_backend_imports_without_the_routewise_package() -> None:
    env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT / "apps" / "backend")}
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, f"stderr tail:\n{proc.stderr[-3000:]}"
    assert "NEUTRAL_IMPORT_OK" in proc.stdout
