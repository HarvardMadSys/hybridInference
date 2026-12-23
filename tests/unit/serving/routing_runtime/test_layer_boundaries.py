"""Architecture boundary tests keeping config and routing_runtime free of Admin HTTP layers."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from serving import routing_runtime

BACKEND_ROOT = Path(__file__).resolve().parents[4] / "apps" / "backend"
ROUTING_RUNTIME_DIR = BACKEND_ROOT / "serving" / "routing_runtime"
CONFIG_DIR = BACKEND_ROOT / "serving" / "config"

FORBIDDEN_ADMIN_PREFIX = "serving.servers.routers.admin"
FORBIDDEN_SERVER_HTTP_MODULES = (
    "serving.servers.routers",
    "serving.servers.deps",
    "serving.servers.bootstrap",
    "serving.servers.app",
)
FORBIDDEN_HTTP_PACKAGES = {"fastapi", "starlette"}


def _module_name_for_file(path: Path) -> str:
    rel = path.relative_to(BACKEND_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_import_from(path: Path, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    package_parts = _module_name_for_file(path).split(".")
    if path.name != "__init__.py":
        package_parts = package_parts[:-1]
    drop = node.level - 1
    if drop > len(package_parts):
        return node.module or ""
    base = package_parts[: len(package_parts) - drop]
    if node.module:
        return ".".join([*base, node.module])
    return ".".join(base)


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import_from(path, node)
            if resolved:
                imports.append((node.lineno, resolved))
                for alias in node.names:
                    if alias.name != "*":
                        imports.append((node.lineno, f"{resolved}.{alias.name}"))
    return imports


def test_routing_runtime_has_no_admin_or_http_framework_imports() -> None:
    py_files = sorted(ROUTING_RUNTIME_DIR.rglob("*.py"))
    assert py_files, "expected routing_runtime modules"
    violations: list[str] = []
    for path in py_files:
        for lineno, module in _imported_modules(path):
            top = module.split(".", 1)[0]
            if (
                module == FORBIDDEN_ADMIN_PREFIX
                or module.startswith(f"{FORBIDDEN_ADMIN_PREFIX}.")
                or any(
                    module == prefix or module.startswith(f"{prefix}.")
                    for prefix in FORBIDDEN_SERVER_HTTP_MODULES
                )
                or top in FORBIDDEN_HTTP_PACKAGES
            ):
                rel = path.relative_to(BACKEND_ROOT)
                violations.append(f"{rel}:{lineno} imports {module!r}")
    assert not violations, "routing_runtime must stay HTTP-agnostic:\n" + "\n".join(violations)


def test_serving_config_has_no_admin_router_imports() -> None:
    py_files = sorted(CONFIG_DIR.rglob("*.py"))
    assert py_files, "expected serving/config modules"
    violations: list[str] = []
    for path in py_files:
        for lineno, module in _imported_modules(path):
            if module == FORBIDDEN_ADMIN_PREFIX or module.startswith(f"{FORBIDDEN_ADMIN_PREFIX}."):
                rel = path.relative_to(BACKEND_ROOT)
                violations.append(f"{rel}:{lineno} imports {module!r}")
    assert not violations, "serving/config must not import admin HTTP routers:\n" + "\n".join(
        violations
    )


def test_routing_config_modules_have_no_fastapi_or_server_http_imports() -> None:
    checked = [
        CONFIG_DIR / "routing_sync.py",
        CONFIG_DIR / "nimbus_catalog.py",
        CONFIG_DIR / "nimbus_instances.py",
        CONFIG_DIR / "nimbus_routes.py",
    ]
    violations: list[str] = []
    for path in checked:
        for lineno, module in _imported_modules(path):
            top = module.split(".", 1)[0]
            if top in FORBIDDEN_HTTP_PACKAGES or any(
                module == prefix or module.startswith(f"{prefix}.")
                for prefix in FORBIDDEN_SERVER_HTTP_MODULES
            ):
                rel = path.relative_to(BACKEND_ROOT)
                violations.append(f"{rel}:{lineno} imports {module!r}")
    assert not violations, (
        "routing config modules must not depend on FastAPI or HTTP server modules:\n"
        + "\n".join(violations)
    )


def test_every_exported_routing_runtime_symbol_has_a_production_caller() -> None:
    referenced: set[str] = set()
    for path in sorted(BACKEND_ROOT.rglob("*.py")):
        if ROUTING_RUNTIME_DIR in path.parents:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        runtime_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                resolved = _resolve_import_from(path, node)
                if resolved == "serving.routing_runtime" or resolved.startswith(
                    "serving.routing_runtime."
                ):
                    for alias in node.names:
                        if alias.name in {"errors", "provider_specs", "snapshot"}:
                            runtime_aliases.add(alias.asname or alias.name)
                        else:
                            referenced.add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "serving.routing_runtime" or alias.name.startswith(
                        "serving.routing_runtime."
                    ):
                        runtime_aliases.add(alias.asname or alias.name)
        if runtime_aliases:
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in runtime_aliases
                ):
                    referenced.add(node.attr)

    unused = sorted(set(routing_runtime.__all__) - referenced)
    assert not unused, f"routing_runtime exports symbols with no production callers: {unused}"


def test_isolated_synchronizer_refresh_loads_no_admin_or_bootstrap_modules() -> None:
    code = """
import asyncio, sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
import serving.routing_runtime
from serving.config import revisions
from serving.config.routing_sync import RoutingSynchronizer

class _Ctx:
    def __init__(self, val):
        self._val = val
    async def __aenter__(self):
        return self._val
    async def __aexit__(self, *args):
        return False

async def _main():
    reconciled = []
    conn = SimpleNamespace(
        fetch=AsyncMock(return_value=[{"model_id": "m1", "revision": 2}]),
        fetchrow=AsyncMock(
            return_value={"epoch": "0123456789abcdef", "revision": 2, "contracts": {}}
        ),
        fetchval=AsyncMock(return_value=2),
    )
    conn.transaction = lambda **kw: _Ctx(conn)
    pool = SimpleNamespace(acquire=lambda: _Ctx(conn))
    op_bound = SimpleNamespace(
        list_provider_keys=AsyncMock(return_value=[]),
        list_all_provider_route_configs=AsyncMock(return_value=[]),
        list_all_provider_route_candidates=AsyncMock(return_value=[]),
    )
    services = SimpleNamespace(
        operational_store=SimpleNamespace(on_connection=lambda _: op_bound),
        model_router_transition_locks={},
    )
    async def reconcile_cb(svc, store, model_id, stored):
        reconciled.append((model_id, stored))
    sync = RoutingSynchronizer(
        services,
        pool,
        applied={"m1": 1},
        version=revisions.SourceVersion("0123456789abcdef", 1),
        reconcile_model=reconcile_cb,
        read_routes=AsyncMock(return_value={"m1": "detached-rows"}),
    )
    ok = await sync.refresh(model_id="m1")
    assert ok is True and reconciled == [("m1", "detached-rows")], reconciled

asyncio.run(_main())
forbidden = (
    "serving.servers.routers",
    "serving.servers.deps",
    "serving.servers.bootstrap",
    "serving.servers.app",
)
loaded = sorted(
    m for m in sys.modules
    if any(m == p or m.startswith(p + ".") for p in forbidden)
)
assert not loaded, f"unexpected HTTP/server modules loaded: {loaded}"
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
