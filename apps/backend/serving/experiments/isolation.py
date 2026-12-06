"""Backstops that keep an experiment's shadow from writing anything of the user's.

A shadow is kept apart by what it is handed (:mod:`serving.experiments.shadow`):
a request log that keeps its row instead of writing it, a cost tracker with no
ledger, a response store that saves nothing, and a router that sends to the
experiment's target alone. The guards here are a backstop for a mistake in that
wiring, never the mechanism.

Each store or ledger a shadow must never write asks :func:`breach` before it
writes. Under a shadow (``req_ctx.SHADOW_RUN``, which only a shadow's own
context carries) the write is skipped, counted, and logged once per experiment
and kind as ``experiment_isolation_breach``: the one record of a shadow's that
still reaches the alert rules (``serving.observability.log_handler``).

This module imports nothing but the request context and logging, so any store
may import it.
"""

from __future__ import annotations

import threading
from collections import Counter

from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

logger = get_logger(__name__)

#: The event a breach is logged as, which the alerting log handler lets through.
BREACH_EVENT = "experiment_isolation_breach"

#: The kinds of write the guards stop.
API_LOG = "api_log"
SPEND = "spend"
SHARED_SPEND = "shared_spend"
RESPONSE_SAVE = "response_save"
REJECTION = "rejection"

#: How many (experiment, kind) pairs are kept apart; the rest are counted together.
_MAX_KEYS = 1024
_OVERFLOW = ("*", "*")

_lock = threading.Lock()
_counts: Counter[tuple[str, str]] = Counter()


def shadow_run() -> str | None:
    """The experiment whose shadow the current context runs, or None for any other request."""
    value = (req_ctx.get() or {}).get(req_ctx.SHADOW_RUN)
    return value if isinstance(value, str) and value else None


def breach(kind: str) -> bool:
    """Whether a write of *kind* is attempted under a shadow, which then must skip it.

    Counts it, and logs it the first time for its experiment and kind.
    """
    experiment_id = shadow_run()
    if experiment_id is None:
        return False
    key = (experiment_id, kind)
    with _lock:
        if key not in _counts and len(_counts) >= _MAX_KEYS:
            key = _OVERFLOW
        _counts[key] += 1
        first = _counts[key] == 1
    if first:
        logger.error(
            "Experiment %s: a shadow tried a %s write, which was skipped. "
            "The shadow's wiring let a write through that it must keep",
            experiment_id,
            kind,
            extra={"event": BREACH_EVENT, "experiment_id": experiment_id, "kind": kind},
        )
    return True


def breaches(experiment_id: str | None = None) -> dict[str, int]:
    """The writes the guards stopped in this process, by kind: one experiment's, or all."""
    with _lock:
        items = list(_counts.items())
    out: Counter[str] = Counter()
    for (counted_id, kind), count in items:
        if experiment_id is None or counted_id == experiment_id:
            out[kind] += count
    return dict(out)


def reset_breaches() -> None:
    """Forget every count (for tests)."""
    with _lock:
        _counts.clear()
