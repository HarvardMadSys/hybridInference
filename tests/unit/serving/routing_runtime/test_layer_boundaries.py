"""Architecture boundary tests keeping config and routing_runtime free of Admin HTTP layers."""

from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
BACKEND_ROOT = REPO_ROOT / "apps" / "backend"
OPS_ROOT = REPO_ROOT / "ops"
ROUTING_DIR = BACKEND_ROOT / "routing"
ROUTING_RUNTIME_DIR = BACKEND_ROOT / "serving" / "routing_runtime"
CONFIG_DIR = BACKEND_ROOT / "serving" / "config"
ROUTING_RUNTIME_SUBMODULES = (
    "errors",
    "refresh",
    "provider_specs",
    "snapshot",
    "fence",
    "specs",
    "view",
    "reasoning",
    "bundle",
    "checkout",
    "seeding",
    "credentials",
    "compiler",
    "reconciler",
)

FORBIDDEN_ADMIN_PREFIX = "serving.servers.routers.admin"
FORBIDDEN_SERVER_HTTP_MODULES = (
    "serving.servers.routers",
    "serving.servers.deps",
    "serving.servers.bootstrap",
    "serving.servers.app",
)
FORBIDDEN_HTTP_PACKAGES = {"fastapi", "starlette"}
FORBIDDEN_ROUTING_SERVING_PREFIXES = (
    "serving.servers",
    "serving.admin",
    "serving.schemas_admin",
    "serving.observability",
    "serving.config",
    "serving.routing_runtime",
    "serving.storage",
    "serving.batch",
    "serving.experiments",
    "serving.shared_spend",
    "serving.utils.context",
    "serving.utils.workers",
)
ALLOWED_ROUTING_SERVING_PREFIXES = (
    "serving.adapters",
    "serving.exceptions",
    "serving.pricing",
    "serving.stream",
    "serving.utils.logging",
    "serving.utils.tokens",
)
FORBIDDEN_ROUTING_RUNTIME_LOADED_PREFIXES = (
    "serving.admin",
    "serving.schemas_admin",
    "serving.observability",
    "serving.routing_runtime",
    "serving.batch",
    "serving.experiments",
    "serving.shared_spend",
    "serving.utils.workers",
    "serving.servers.routers",
    "serving.servers.deps",
    "serving.servers.bootstrap",
    "serving.servers.app",
)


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


def test_routing_runtime_init_and_errors_stay_lightweight() -> None:
    init_path = ROUTING_RUNTIME_DIR / "__init__.py"
    init_tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    init_imports = [
        node for node in ast.walk(init_tree) if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    assert not init_imports, (
        "serving/routing_runtime/__init__.py must stay free of eager imports so importing "
        "errors or refresh never drags in provider_specs, adapters, or registry"
    )

    errors_path = ROUTING_RUNTIME_DIR / "errors.py"
    errors_tree = ast.parse(errors_path.read_text(encoding="utf-8"), filename=str(errors_path))
    errors_funcs = [
        node.name
        for node in errors_tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    assert not errors_funcs, f"errors.py should define only exceptions, found: {errors_funcs}"

    errors_mod = importlib.import_module("serving.routing_runtime.errors")
    errors_classes = [node.name for node in errors_tree.body if isinstance(node, ast.ClassDef)]
    assert errors_classes, "expected exception classes in errors.py"
    for cls_name in errors_classes:
        cls = getattr(errors_mod, cls_name)
        assert issubclass(cls, BaseException), f"errors.py defines non-exception class {cls_name!r}"

    bad_error_imports = [
        module
        for _, module in _imported_modules(errors_path)
        if module.startswith("serving.") or module in {"asyncio", "dataclasses"}
    ]
    assert not bad_error_imports, (
        f"errors.py imports unexpected runtime modules: {bad_error_imports}"
    )

    code = """
import sys
import serving.config.nimbus_instances

forbidden = (
    "serving.routing_runtime.provider_specs",
    "serving.routing_runtime.snapshot",
    "serving.routing_runtime.refresh",
    "serving.adapters",
    "serving.servers.registry",
)
loaded = sorted(
    m for m in sys.modules
    if any(m == p or m.startswith(p + ".") for p in forbidden)
)
assert not loaded, f"importing nimbus_instances loaded unrelated modules: {loaded}"
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_no_dual_track_or_cut_features_in_backend() -> None:
    """PR 2 must leave zero dual-track compatibility branches or cut/deferred abstractions."""
    forbidden_names = frozenset(
        {
            # Deleted legacy / dual-track compatibility symbols
            "_uses_unified_reconciler",
            "has_unified_reconciler",
            "read_stored_model_routes",
            "StoredModelRoutes",
            "ReconcileModelFn",
            # Cut / deferred features
            "SharedConcurrencyPoolRegistry",
            "concurrency_pool_registry",
            "quota_snapshot_store",
            "CrossModelPoolConflictError",
            "reconcile_coordinated_pool_group",
            "refund_uncharged",
            "_PinnedCapacityReservation",
            "ModelRoutingCompiler",
            "compile_model",
        }
    )
    violations: list[str] = []
    for path in sorted(BACKEND_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(BACKEND_ROOT)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in forbidden_names:
                    violations.append(f"{rel}:{node.lineno} defines forbidden symbol {node.name!r}")
            elif isinstance(node, ast.Name):
                if node.id in forbidden_names:
                    violations.append(
                        f"{rel}:{node.lineno} references forbidden symbol {node.id!r}"
                    )
            elif isinstance(node, ast.Attribute):
                if node.attr in forbidden_names:
                    violations.append(
                        f"{rel}:{node.lineno} accesses forbidden attribute {node.attr!r}"
                    )
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in forbidden_names:
                        violations.append(
                            f"{rel}:{node.lineno} imports forbidden symbol {alias.name!r}"
                        )
    assert not violations, "Found forbidden dual-track or cut-feature symbols:\n" + "\n".join(
        violations
    )


def test_every_public_routing_runtime_symbol_has_non_import_production_usage() -> None:
    submod_files = {name: ROUTING_RUNTIME_DIR / f"{name}.py" for name in ROUTING_RUNTIME_SUBMODULES}
    expected_symbols: set[tuple[str, str]] = set()
    for submod, path in submod_files.items():
        mod = importlib.import_module(f"serving.routing_runtime.{submod}")
        exported = getattr(mod, "__all__", None)
        assert exported, f"serving.routing_runtime.{submod} must declare a non-empty __all__"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        top_level_public: set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not node.name.startswith("_"):
                    top_level_public.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Name)
                        and not target.id.startswith("_")
                        and target.id != "logger"
                    ):
                        top_level_public.add(target.id)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and not node.target.id.startswith("_")
                and node.target.id != "logger"
            ):
                top_level_public.add(node.target.id)
        assert top_level_public == set(exported), (
            f"serving.routing_runtime.{submod}.__all__ diverges from top-level public names: "
            f"extra={sorted(set(exported) - top_level_public)}, "
            f"missing={sorted(top_level_public - set(exported))}"
        )
        for symbol in exported:
            expected_symbols.add((submod, symbol))

    prod_files = [
        p
        for p in [*sorted(BACKEND_ROOT.rglob("*.py")), *sorted(OPS_ROOT.rglob("*.py"))]
        if p != ROUTING_RUNTIME_DIR / "__init__.py"
    ]
    used: set[tuple[str, str]] = set()

    class _UsageVisitor(ast.NodeVisitor):
        def __init__(
            self,
            current_path: Path,
            sym_aliases: dict[str, tuple[str, str]],
            mod_aliases: dict[str, str],
        ) -> None:
            self._path = current_path
            self._symbol_aliases = sym_aliases
            self._submod_aliases = mod_aliases

        def visit_Import(self, _node: ast.Import) -> None:
            return

        def visit_ImportFrom(self, _node: ast.ImportFrom) -> None:
            return

        def visit_Name(self, node: ast.Name) -> None:
            origin = self._symbol_aliases.get(node.id)
            if origin is not None and self._path != submod_files[origin[0]]:
                used.add(origin)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if isinstance(node.value, ast.Name) and node.value.id in self._submod_aliases:
                origin_submod = self._submod_aliases[node.value.id]
                if self._path != submod_files[origin_submod]:
                    used.add((origin_submod, node.attr))
            self.generic_visit(node)

    for path in prod_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        symbol_aliases: dict[str, tuple[str, str]] = {}
        submod_aliases: dict[str, str] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                resolved = _resolve_import_from(path, node)
                if resolved == "serving.routing_runtime":
                    for alias in node.names:
                        if alias.name in submod_files:
                            submod_aliases[alias.asname or alias.name] = alias.name
                elif resolved.startswith("serving.routing_runtime."):
                    submod = resolved.removeprefix("serving.routing_runtime.")
                    if submod in submod_files:
                        for alias in node.names:
                            if alias.name != "*":
                                symbol_aliases[alias.asname or alias.name] = (submod, alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("serving.routing_runtime."):
                        submod = alias.name.removeprefix("serving.routing_runtime.")
                        if submod in submod_files and alias.asname:
                            submod_aliases[alias.asname] = submod

        if not symbol_aliases and not submod_aliases:
            continue

        _UsageVisitor(path, symbol_aliases, submod_aliases).visit(tree)

    unused = sorted(expected_symbols - used)
    assert not unused, (
        f"routing_runtime submodules export symbols with no non-import production usage: {unused}"
    )


def test_isolated_synchronizer_refresh_loads_no_admin_or_bootstrap_modules() -> None:
    code = """
import asyncio, sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from serving.config import revisions
from serving.config.routing_sync import RoutingSynchronizer
from serving.routing_runtime.fence import RoutingSecurityGate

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
        list_provider_keys_full=AsyncMock(return_value=[]),
        list_disabled_provider_env_key_hashes=AsyncMock(return_value=set()),
        list_removed_provider_env_key_hashes=AsyncMock(return_value=set()),
        list_provider_env_key_min_roles=AsyncMock(return_value={}),
        list_provider_key_min_roles=AsyncMock(return_value={}),
        list_provider_key_states=AsyncMock(return_value={}),
        list_all_provider_route_configs=AsyncMock(return_value=[]),
        list_all_provider_route_candidates=AsyncMock(return_value=[]),
    )
    op_bound.on_connection = lambda _: op_bound
    async def reconcile_cb(model_id, *, op_store=None):
        reconciled.append(model_id)
    reconciler = SimpleNamespace(
        security_gate=RoutingSecurityGate(),
        canonical_model_id=lambda model_id: model_id,
        reconcile_model=reconcile_cb,
        live_table=SimpleNamespace(all_bundles=lambda: {}),
        catalog_seeds={},
    )
    services = SimpleNamespace(
        operational_store=op_bound,
        model_router_transition_locks={},
        routing_reconciler=reconciler,
    )
    sync = RoutingSynchronizer(
        services,
        pool,
        applied={"m1": 1},
        version=revisions.SourceVersion("0123456789abcdef", 1),
        reload_exclusions=AsyncMock(),
    )
    ok = await sync.refresh(model_id="m1")
    assert ok is True and reconciled == ["m1"], reconciled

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


def _matches_any_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in prefixes)


def _import_targets(path: Path) -> list[tuple[int, str]]:
    """Return every concrete import target (including TYPE_CHECKING blocks)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolve_import_from(path, node)
            if not resolved:
                continue
            for alias in node.names:
                if alias.name == "*":
                    targets.append((node.lineno, resolved))
                else:
                    targets.append((node.lineno, f"{resolved}.{alias.name}"))
    return targets


def test_routing_package_only_imports_whitelisted_serving_modules() -> None:
    """Static AST gate enforcing DIP boundaries across ``apps/backend/routing/``."""
    py_files = sorted(ROUTING_DIR.rglob("*.py"))
    assert py_files, "expected routing modules"
    violations: list[str] = []
    for path in py_files:
        rel = path.relative_to(BACKEND_ROOT)
        for lineno, target in _import_targets(path):
            top = target.split(".", 1)[0]
            if top in FORBIDDEN_HTTP_PACKAGES:
                violations.append(f"{rel}:{lineno} imports forbidden HTTP package {target!r}")
                continue
            if _matches_any_prefix(target, FORBIDDEN_ROUTING_SERVING_PREFIXES):
                violations.append(f"{rel}:{lineno} imports forbidden serving module {target!r}")
                continue
            if (target == "serving" or target.startswith("serving.")) and not _matches_any_prefix(
                target, ALLOWED_ROUTING_SERVING_PREFIXES
            ):
                violations.append(
                    f"{rel}:{lineno} imports non-whitelisted serving module {target!r}"
                )
    assert not violations, "routing/ violates serving layer boundary:\n" + "\n".join(violations)


def test_routing_imports_load_no_upper_serving_layers_or_config_listeners_in_clean_subprocess() -> (
    None
):
    """Clean-subprocess gate keeping upper serving layers and routing ``on_change`` hooks unloaded."""
    modules_to_import = (
        "routing",
        "routing.config",
        "routing.endpoint_health",
        "routing.prefill_load",
        "routing.routers",
        "routing.nimbus",
        "routing.hybrid",
        "routing.backends_leaf",
        "routing.routewise.quota",
        "routing.routewise.hedging",
        "routing.routewise.router",
    )
    code = f"""
import importlib
import sys

for mod_name in {modules_to_import!r}:
    importlib.import_module(mod_name)

forbidden = {FORBIDDEN_ROUTING_RUNTIME_LOADED_PREFIXES!r}
loaded = sorted(
    m for m in sys.modules
    if any(m == p or m.startswith(p + ".") for p in forbidden)
)
assert not loaded, f"importing routing modules transitively loaded upper serving layers: {{loaded}}"

app_config = sys.modules.get("serving.config.app_config")
if app_config is not None:
    routing_listeners = [
        f"{{getattr(fn, '__module__', '')}}.{{getattr(fn, '__qualname__', repr(fn))}}"
        for fn in getattr(app_config, "_LISTENERS", ())
        if getattr(fn, "__module__", "").startswith("routing")
    ]
    assert not routing_listeners, (
        f"importing routing modules registered app_config on_change listeners: {{routing_listeners}}"
    )
"""
    env = {**os.environ, "PYTHONPATH": str(BACKEND_ROOT)}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
