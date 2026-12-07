"""The backend must import with LOG_LEVEL and LOG_FORMAT set in its environment.

Logging reads both through the database-backed configuration when the first
module asks for a logger, while the application is still importing. Reading a
setting once built the configuration registry, which imports the provider
adapters. They ask for a logger in turn, so the gateway failed to start with
``ImportError: cannot import name '_PROVIDER_ENV_KEY_VARS' from partially
initialized module 'serving.adapters.dynamic_keys'``. Only a fresh interpreter
imports in the order a booting gateway does.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]


def test_the_backend_imports_with_log_level_and_log_format_set() -> None:
    env = {
        **os.environ,
        "PYTHONPATH": str(_REPO_ROOT / "apps" / "backend"),
        "LOG_LEVEL": "WARNING",
        "LOG_FORMAT": "json",
    }
    proc = subprocess.run(
        [sys.executable, "-c", "import serving.servers.app; print('BACKEND_IMPORT_OK')"],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, f"stderr tail:\n{proc.stderr[-3000:]}"
    assert "BACKEND_IMPORT_OK" in proc.stdout
