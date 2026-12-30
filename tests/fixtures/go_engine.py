"""The benchmark's Go mock and load engine, built once per test process.

Each build of the same source takes over a second, and the tests only run the binary.
"""

from __future__ import annotations

import atexit
import functools
import tempfile
from pathlib import Path

from benchmark.common.harness import compile_go_engine


@functools.cache
def go_engine() -> Path:
    """Return the engine's path, building it on the first call."""
    directory = tempfile.TemporaryDirectory(prefix="go-engine-")
    atexit.register(directory.cleanup)
    return compile_go_engine(Path(directory.name))
