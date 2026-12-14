"""Time CPU-bound work in a test without the coverage tracer in it."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


@contextmanager
def untraced() -> Iterator[None]:
    """Run the block with this thread's line tracer removed, then put it back.

    CI runs the unit tests under coverage, whose tracer made the pure-Python
    loops of the linear-time tests about seven times slower; with the runners'
    own slowdown that took a 0.09 s accumulation past its 2.5 s bound (#2099).
    ``pytest.mark.no_cover`` doesn't help there: an xdist worker runs two
    coverage instances, and pausing pytest-cov's hands the thread to the other.
    A thread has one tracer, so removing it covers both. Only this thread's:
    work another thread does stays traced, and isn't in the thread's CPU time.

    This assumes coverage's settrace core, its default before Python 3.14. On
    the ``sysmon`` core (``COVERAGE_CORE=sysmon``, or a later default) coverage
    doesn't use ``sys.settrace``, and this block removes nothing.
    """
    tracer = sys.gettrace()
    sys.settrace(None)
    try:
        yield
    finally:
        sys.settrace(tracer)
