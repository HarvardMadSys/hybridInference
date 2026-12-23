"""Contracts for the read-only route-table composition port."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest

from routing.backends_contract import _adapters_in_router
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


@pytest.mark.unit
def test_one_models_lookup_answers_as_the_catalog_scan():
    """Aliases two models claim, removed keys and staged routes included."""
    router = FixedRouter()
    # "shared" is an alias of both a and b, and a's alias "b" is b's own id.
    router.register_route("a", [(_adapter("a", "a:1"), 1.0)], aliases=["shared", "b", "a-only"])
    router.register_route(
        "b",
        [(_adapter("b", "b:1", provider="off"), 1.0), (_adapter("b", "b:2"), 3.0)],
        aliases=["shared", "b-only"],
    )
    # b re-registered without its first aliases: "b-only" keeps the older entry.
    router.register_route("b", [(_adapter("b", "b:3"), 1.0)])
    # c lost its canonical key and is reachable by its alias alone.
    router.register_route("c", [(_adapter("c", "c:1"), 1.0)], aliases=["c-alias"])
    router.routes.pop("c")
    router.register_route("staged", [(_adapter("staged", "staged:1"), 1.0)], published=False)
    router.register_route(
        "half-staged", [(_adapter("half-staged", "old:1"), 1.0)], aliases=["half-alias"]
    )
    router.register_route("half-staged", [(_adapter("half-staged", "new:1"), 1.0)], published=False)
    router.weight_override_resolver = SimpleNamespace(
        get_snapshot_for_model=lambda model_id: {"b:2": 0.25} if model_id == "b" else {}
    )
    router.disabled_provider_resolver = SimpleNamespace(
        is_disabled=lambda provider: provider == "off"
    )
    scan_only = SimpleNamespace(
        iter_effective_routes=router.iter_effective_routes, canonical_id=router.canonical_id
    )
    model_ids = [*router.routes, "c", "unknown"]
    # The cases the lookup must not answer from ``routes[model_id]``.
    assert router.routes["b"] is not router.routes["shared"]
    assert "c" not in router.routes

    for model_id in model_ids:
        canonical = router.canonical_id(model_id)
        scanned = [
            route
            for route in router.iter_effective_routes()
            if route.canonical_model_id == canonical
        ]
        found = router.effective_route_for_model(model_id)
        assert ([found] if found else []) == scanned, model_id
        assert _adapters_in_router(router, model_id) == _adapters_in_router(scan_only, model_id)

    assert router.effective_route_for_model("c") is not None
    assert router.effective_route_for_model("staged") is None
