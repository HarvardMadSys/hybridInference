"""Contracts for the read-only route-table composition port."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest

from routing.routers import FixedRouter


def _adapter(
    model_id: str,
    endpoint_id: str,
    *,
    provider: str | None = None,
) -> Any:
    return SimpleNamespace(
        config=SimpleNamespace(
            id=model_id,
            endpoint_id=endpoint_id,
            provider=provider or endpoint_id,
        )
    )


class _RecordingRLock:
    """Small context-manager wrapper exposing current acquisition depth."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.depth = 0

    def __enter__(self) -> _RecordingRLock:
        self._lock.acquire()
        self.depth += 1
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.depth -= 1
        self._lock.release()


@pytest.mark.unit
def test_effective_route_snapshot_is_built_under_lock_and_releases_it_before_return():
    router = FixedRouter()
    adapter = _adapter("model", "model:primary")
    router.register_route("model", [(adapter, 1.0)])
    recording_lock = _RecordingRLock()
    router._lock = recording_lock  # type: ignore[assignment]

    class _LockCheckingResolver:
        def get_snapshot_for_model(self, _model_id: str) -> dict[str, float]:
            assert recording_lock.depth == 1
            return {}

    router.weight_override_resolver = _LockCheckingResolver()

    snapshot = router.iter_effective_routes()

    assert snapshot[0].adapters == ((adapter, 1.0),)
    assert recording_lock.depth == 0

    acquired_after_return = threading.Event()

    def _acquire_from_another_thread() -> None:
        with recording_lock:
            acquired_after_return.set()

    thread = threading.Thread(target=_acquire_from_another_thread)
    thread.start()
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert acquired_after_return.is_set()
