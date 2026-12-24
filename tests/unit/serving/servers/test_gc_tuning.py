"""The gateway tunes cyclic GC while serving without disabling collection."""

from __future__ import annotations

import gc
import weakref
from unittest.mock import AsyncMock, MagicMock

import pytest

import serving.servers.app as app_module
from serving.servers import gc_tuning


class _Node:
    def __init__(self) -> None:
        self.peer: _Node | None = None


def test_serving_gc_freezes_sets_thresholds_and_restores_on_exit() -> None:
    initial_thresholds = gc.get_threshold()
    initial_frozen = gc.get_freeze_count()
    assert initial_frozen == 0

    with gc_tuning.serving_gc():
        assert gc.isenabled() is True
        assert gc.get_freeze_count() > 0
        assert gc.get_threshold() == gc_tuning.GC_THRESHOLDS

    assert gc.get_threshold() == initial_thresholds
    assert gc.get_freeze_count() == 0
    assert gc.isenabled() is True


def test_serving_gc_still_collects_post_startup_reference_cycles() -> None:
    with gc_tuning.serving_gc():
        assert gc.isenabled() is True
        a, b = _Node(), _Node()
        a.peer, b.peer = b, a
        ref_a = weakref.ref(a)
        del a, b
        gc.collect()
        assert ref_a() is None


def test_serving_gc_never_flips_disabled_gc_state() -> None:
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        with gc_tuning.serving_gc():
            assert gc.isenabled() is False
        assert gc.isenabled() is False
    finally:
        if was_enabled:
            gc.enable()


def test_serving_gc_preserves_outer_freeze_and_nested_contexts() -> None:
    initial_thresholds = gc.get_threshold()
    outer_sentinel = _Node()
    gc.freeze()
    try:
        assert gc.get_freeze_count() > 0
        with gc_tuning.serving_gc():
            assert gc.get_threshold() == gc_tuning.GC_THRESHOLDS
            with gc_tuning.serving_gc():
                assert gc.get_threshold() == gc_tuning.GC_THRESHOLDS
            assert gc.get_threshold() == gc_tuning.GC_THRESHOLDS
        assert gc.get_threshold() == initial_thresholds
        # Outer freeze remains intact (unfreeze would drop count to 0 and return sentinel to tracked).
        assert gc.get_freeze_count() > 0
        assert outer_sentinel not in gc.get_objects()
    finally:
        gc.unfreeze()


def test_serving_gc_restores_state_if_setup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    initial_thresholds = gc.get_threshold()
    orig_set_threshold = gc.set_threshold
    calls = 0

    def fail_first(*args: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        orig_set_threshold(*args)

    monkeypatch.setattr(gc, "set_threshold", fail_first)
    with pytest.raises(RuntimeError, match="boom"), gc_tuning.serving_gc():
        pass

    assert gc.get_threshold() == initial_thresholds
    assert gc.get_freeze_count() == 0


async def test_lifespan_applies_and_restores_serving_gc(monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_module.create_app()
    monkeypatch.setattr(app_module.bootstrap, "initialize", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(app_module.bootstrap, "start_batch_scheduler", MagicMock())
    monkeypatch.setattr(app_module.bootstrap, "shutdown", AsyncMock())

    initial_thresholds = gc.get_threshold()
    async with app_module.lifespan(app):
        assert gc.isenabled() is True
        assert gc.get_freeze_count() > 0
        assert gc.get_threshold() == gc_tuning.GC_THRESHOLDS

    assert gc.get_threshold() == initial_thresholds
    assert gc.get_freeze_count() == 0
