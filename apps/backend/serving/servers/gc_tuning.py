"""Keep CPython's cyclic garbage collector out of long-lived startup objects.

At the end of startup the gateway holds hundreds of thousands of long-lived
container objects (imported modules, FastAPI and Pydantic schemas, compiled
routes, model catalogs, and connection pools). Left in generation 2, every
full collection walks all of them, stalling the single-threaded event loop for
200--350 ms. Under sustained request load that single stall queues dozens of
new requests whose live containers push the young-generation counter past its
threshold again and again, turning one full collection into a feedback loop of
repeated Gen0/Gen1/Gen2 pauses.

:func:`serving_gc` runs once startup finishes:

1. Collects startup temporaries and freezes surviving startup objects into
   CPython's permanent generation (``gc.freeze()``), so future collections
   walk only runtime allocations.
2. Raises the collection thresholds to :data:`GC_THRESHOLDS` so in-flight
   requests can finish and be reclaimed by reference counting before a young
   collection promotes them, while cyclic GC remains enabled and continues to
   reclaim reference cycles on every Gen0/Gen1/Gen2 cycle.

On shutdown (or when a test client exits ``lifespan``), :func:`serving_gc`
restores the prior thresholds and unfreezes only if no outer caller had
already frozen objects.
"""

from __future__ import annotations

import contextlib
import gc
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

#: Serving cyclic-GC thresholds ``(gen0, gen1, gen2)`` applied after
#: ``gc.freeze()``. Keeps Gen0 pauses near ~1--2 ms and active every few
#: seconds under load while cutting young-generation churn ~8x compared with
#: CPython defaults.
GC_THRESHOLDS: tuple[int, int, int] = (5_000, 20, 20)

_active_depth = 0
_saved_thresholds: tuple[int, int, int] | None = None
_should_unfreeze = False


@contextlib.contextmanager
def serving_gc() -> Iterator[None]:
    """Freeze startup objects and apply serving GC thresholds until shutdown.

    Never disables or re-enables cyclic garbage collection. Nested entries
    (for example across test clients) keep the outermost saved state and only
    unfreeze and restore thresholds when the outermost context exits.
    """
    global _active_depth, _saved_thresholds, _should_unfreeze

    if _active_depth == 0:
        saved = gc.get_threshold()
        unfreeze = gc.get_freeze_count() == 0
        try:
            gc.collect()
            gc.freeze()
            gc.set_threshold(*GC_THRESHOLDS)
        except BaseException:
            gc.set_threshold(*saved)
            if unfreeze:
                gc.unfreeze()
            raise
        _saved_thresholds = saved
        _should_unfreeze = unfreeze
        logger.info(
            "GC: froze %d startup objects; thresholds %s -> %s",
            gc.get_freeze_count(),
            saved,
            GC_THRESHOLDS,
        )
    _active_depth += 1
    try:
        yield
    finally:
        _active_depth -= 1
        if _active_depth == 0:
            saved, unfreeze = _saved_thresholds, _should_unfreeze
            _saved_thresholds = None
            _should_unfreeze = False
            if saved is not None:
                gc.set_threshold(*saved)
            if unfreeze:
                gc.unfreeze()
