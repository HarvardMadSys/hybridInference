"""Settings the configuration can change must be read when used, not when imported."""

from __future__ import annotations

import ast
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[4] / "apps" / "backend"

# Module constants recomputed by an app_config listener. Importing one by name
# binds the value it had at import, before the configuration loaded.
_CONFIGURED_CONSTANTS = {
    "_COMPLETION_TIMEOUT_S",
    "PREFILL_AWARE_ENABLED",
    "ELEPHANT_TOKENS",
    "ELEPHANT_LIMIT",
    "INTERVENE_TOKENS",
    "AFFINITY_BACKLOG_CEILING",
    "PRIORITY_INTERACTIVE",
    "PRIORITY_LARGE",
    "PRIORITY_ELEPHANT",
    "_PREFIX_HINT_TTL_SEC",
    "AFFINITY_ENABLED",
    "AFFINITY_MAX_AGE_SECONDS",
    "_MAX_STREAM_IDLE",
    "_MAX_FIRST_FRAME_IDLE",
    "_SMALL_MAXTOK_REROUTE_TARGET",
    "_SMALL_MAXTOK_THRESHOLD",
    "_SMALL_MAXTOK_FLOOR",
}


def test_no_backend_module_imports_a_configured_constant_by_name() -> None:
    offenders = []
    for path in sorted(_BACKEND.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not any(name in source for name in _CONFIGURED_CONSTANTS):
            continue
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name in _CONFIGURED_CONSTANTS:
                        offenders.append(f"{path.relative_to(_BACKEND)}:{node.lineno} {alias.name}")
    assert offenders == [], (
        "these imports freeze a configuration-driven value; read it through the "
        f"owning module at call time instead: {offenders}"
    )
