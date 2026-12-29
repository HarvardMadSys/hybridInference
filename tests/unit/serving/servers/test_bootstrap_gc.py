"""Unit tests for bootstrap serving GC freeze and threshold configuration."""

from __future__ import annotations

import asyncio
import gc
import weakref
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from serving.servers import bootstrap


class _CyclicNode:
    """An object only cyclic GC can collect."""

    def __init__(self) -> None:
        self.itself = self


@pytest.fixture(autouse=True)
def _clean_gc_state():
    """Ensure every test starts and ends with clean GC state."""
    original_thresholds = gc.get_threshold()
    was_enabled = gc.isenabled()
    bootstrap.restore_serving_gc()
    gc.unfreeze()
    yield
    bootstrap.restore_serving_gc()
    gc.unfreeze()
    gc.set_threshold(*original_thresholds)
    if was_enabled and not gc.isenabled():
        gc.enable()


def _minimal_services(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "routing_sync": None,
        "batch_scheduler": None,
        "experiment_runner": None,
        "pricing_sync": None,
        "nimbus_refresh_task": None,
        "experiment_refresh_task": None,
        "lab_machine_refresh_task": None,
        "batch_route_refresh_task": None,
        "runtime_settings": None,
        "alert_engine": None,
        "routing_manager": None,
        "live_routing_table": None,
        "managed_routers": [],
        "completions_logger": None,
        "routing_reconciler": None,
        "router": None,
        "embedding_adapters": None,
        "log_store": None,
        "operational_store": None,
        "db_pools": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_configure_and_restore_serving_gc_defaults(monkeypatch):
    monkeypatch.delenv(bootstrap.GC_FREEZE_ENV, raising=False)
    monkeypatch.delenv(bootstrap.GC_THRESHOLDS_ENV, raising=False)

    initial_thresholds = gc.get_threshold()
    loaded_before = [_CyclicNode() for _ in range(100)]

    bootstrap.configure_serving_gc()
    try:
        assert gc.isenabled() is True
        assert bootstrap.DEFAULT_GC_THRESHOLDS == (50000, 20, 20)
        assert gc.get_threshold() == (50000, 20, 20)
        assert gc.get_freeze_count() > 0
        walked = {id(obj) for obj in gc.get_objects()}
        assert not any(id(node) in walked for node in loaded_before)

        # Objects constructed after configure_serving_gc (e.g. Admin-replaceable routers)
        # remain tracked and collectable.
        router = _CyclicNode()
        ref = weakref.ref(router)
        del router
        gc.collect()
        assert ref() is None
    finally:
        bootstrap.restore_serving_gc()

    assert gc.get_threshold() == initial_thresholds
    assert gc.get_freeze_count() > 0
    assert gc.isenabled() is True


def test_hi_gc_thresholds_env_overrides_and_default_sentinel(monkeypatch):
    initial_thresholds = gc.get_threshold()

    monkeypatch.setenv(bootstrap.GC_FREEZE_ENV, "0")
    monkeypatch.setenv(bootstrap.GC_THRESHOLDS_ENV, "75000,25,30")
    before_freeze = gc.get_freeze_count()
    bootstrap.configure_serving_gc()
    assert gc.get_threshold() == (75000, 25, 30)
    assert gc.get_freeze_count() == before_freeze
    assert gc.isenabled() is True
    bootstrap.restore_serving_gc()
    assert gc.get_threshold() == initial_thresholds

    # "default" / "python" leaves Python's thresholds untouched.
    for sentinel in ("default", "PYTHON", "none", "off"):
        monkeypatch.setenv(bootstrap.GC_THRESHOLDS_ENV, sentinel)
        bootstrap.configure_serving_gc()
        assert gc.get_threshold() == initial_thresholds
        bootstrap.restore_serving_gc()


@pytest.mark.parametrize(
    "bad_value",
    [
        "0,10,10",
        "20000,0,10",
        "20000,10,0",
        "-1,10,10",
        "20000,20",
        "20000,20,20,20",
        "not,valid,ints",
        "999999999,10,10",
        "20000,99999,10",
    ],
)
def test_invalid_or_zero_gc_thresholds_are_rejected_and_never_disable_gc(monkeypatch, bad_value):
    initial_thresholds = gc.get_threshold()
    monkeypatch.setenv(bootstrap.GC_FREEZE_ENV, "0")
    monkeypatch.setenv(bootstrap.GC_THRESHOLDS_ENV, bad_value)

    bootstrap.configure_serving_gc()

    assert gc.isenabled() is True
    assert gc.get_threshold() == initial_thresholds


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        ("true", True),
        ("0", False),
        ("false", False),
        ("off", False),
        ("no", False),
        ("bogus", True),
    ],
)
def test_gc_freeze_env_parsing(raw, expected):
    assert bootstrap._gc_freeze_enabled(raw) is expected


@pytest.mark.asyncio
async def test_initialize_failure_restores_gc_state(monkeypatch):
    initial_thresholds = gc.get_threshold()
    monkeypatch.setenv(bootstrap.GC_FREEZE_ENV, "1")
    monkeypatch.setenv(bootstrap.GC_THRESHOLDS_ENV, "30000,15,15")

    monkeypatch.setattr(bootstrap, "load_dotenv", lambda: None)
    monkeypatch.setattr(bootstrap, "setup_logging", lambda: None)
    monkeypatch.setattr(bootstrap, "load_backend_extensions", lambda: None)
    monkeypatch.setattr(bootstrap, "_load_app_config", AsyncMock())
    monkeypatch.setattr(bootstrap.app_config, "require_valid_environment", lambda: None)
    monkeypatch.setattr(bootstrap, "database_enabled", lambda: False)
    monkeypatch.setattr(bootstrap.alert_history_runtime, "start_runtime", lambda **_: None)

    seen_inside: dict[str, Any] = {}

    async def boom(**_kwargs):
        seen_inside["thresholds"] = gc.get_threshold()
        seen_inside["frozen"] = gc.get_freeze_count()
        raise RuntimeError("boom during service init")

    monkeypatch.setattr(bootstrap, "_initialize_services", boom)

    with pytest.raises(RuntimeError, match="boom during service init"):
        await bootstrap.initialize()

    assert seen_inside["thresholds"] == (30000, 15, 15)
    assert int(seen_inside["frozen"]) > 0
    assert gc.get_threshold() == initial_thresholds
    assert gc.get_freeze_count() > 0
    assert gc.isenabled() is True


@pytest.mark.asyncio
async def test_shutdown_restores_gc_state(monkeypatch):
    initial_thresholds = gc.get_threshold()
    monkeypatch.setenv(bootstrap.GC_FREEZE_ENV, "1")
    monkeypatch.setenv(bootstrap.GC_THRESHOLDS_ENV, "25000,20,20")

    bootstrap.configure_serving_gc()
    assert gc.get_threshold() == (25000, 20, 20)
    assert gc.get_freeze_count() > 0

    monkeypatch.setattr(bootstrap.app_config, "stop_refresh", AsyncMock())
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap.spend_ledger, "flush_all", AsyncMock())
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())

    await bootstrap.shutdown(_minimal_services())  # type: ignore[arg-type]

    assert gc.get_threshold() == initial_thresholds
    assert gc.get_freeze_count() > 0
    assert gc.isenabled() is True


@pytest.mark.asyncio
async def test_app_lifespan_with_bootstrap_gc_keeps_services_collectable_and_restores(monkeypatch):
    from fastapi import FastAPI

    from serving.servers import app as app_module

    initial_thresholds = gc.get_threshold()
    before_freeze = gc.get_freeze_count()
    monkeypatch.delenv(bootstrap.GC_FREEZE_ENV, raising=False)
    monkeypatch.delenv(bootstrap.GC_THRESHOLDS_ENV, raising=False)

    monkeypatch.setattr(bootstrap, "load_dotenv", lambda: None)
    monkeypatch.setattr(bootstrap, "setup_logging", lambda: None)
    monkeypatch.setattr(bootstrap, "load_backend_extensions", lambda: None)
    monkeypatch.setattr(bootstrap, "_load_app_config", AsyncMock())
    monkeypatch.setattr(bootstrap.app_config, "require_valid_environment", lambda: None)
    monkeypatch.setattr(bootstrap, "database_enabled", lambda: False)
    monkeypatch.setattr(bootstrap.alert_history_runtime, "start_runtime", lambda **_: None)
    monkeypatch.setattr(app_module.bootstrap, "start_batch_scheduler", lambda *_: None)

    created_services: list[SimpleNamespace] = []

    async def fake_init_services(**_kwargs):
        svc = _minimal_services(router=_CyclicNode())
        created_services.append(svc)
        return svc

    monkeypatch.setattr(bootstrap, "_initialize_services", fake_init_services)
    monkeypatch.setattr(bootstrap.app_config, "stop_refresh", AsyncMock())
    monkeypatch.setattr(bootstrap.live_config.COORDINATOR, "stop", AsyncMock())
    monkeypatch.setattr(bootstrap.email_scheduler, "stop_scheduler", lambda: None)
    monkeypatch.setattr(bootstrap.spend_ledger, "flush_all", AsyncMock())
    monkeypatch.setattr(bootstrap, "flush_settling", AsyncMock())
    monkeypatch.setattr(bootstrap.alert_history_runtime, "stop_runtime", AsyncMock())
    monkeypatch.setattr(bootstrap, "close_nimbus_lease_clients", AsyncMock())

    async with app_module.lifespan(FastAPI()):
        assert gc.isenabled() is True
        assert gc.get_freeze_count() > 0
        assert gc.get_threshold() == bootstrap.DEFAULT_GC_THRESHOLDS

        # A router instantiated during _initialize_services stays unfrozen and collectable.
        svc = created_services[0]
        ref = weakref.ref(svc.router)
        svc.router = None
        gc.collect()
        assert ref() is None

    assert gc.get_freeze_count() >= before_freeze
    assert gc.get_threshold() == initial_thresholds
    assert gc.isenabled() is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("shutdown failed"), asyncio.CancelledError()])
async def test_interrupted_shutdown_restores_gc_before_propagating(monkeypatch, failure):
    original = gc.get_threshold()
    monkeypatch.setenv(bootstrap.GC_THRESHOLDS_ENV, "24000,22,22")
    monkeypatch.setenv(bootstrap.GC_FREEZE_ENV, "1")
    bootstrap.configure_serving_gc()
    assert gc.get_threshold() == (24000, 22, 22)
    sync = SimpleNamespace(stop=AsyncMock(side_effect=failure))
    with pytest.raises(type(failure)):
        await bootstrap.shutdown(_minimal_services(routing_sync=sync))  # type: ignore[arg-type]
    assert gc.get_threshold() == original
    assert gc.get_freeze_count() > 0


def test_restore_serving_gc_never_calls_gc_unfreeze(monkeypatch):
    """restore_serving_gc restores thresholds only and never unfreezes global GC state."""
    unfreeze_calls = 0

    def _forbid_unfreeze() -> None:
        nonlocal unfreeze_calls
        unfreeze_calls += 1
        raise AssertionError("restore_serving_gc must not call process-global gc.unfreeze()")

    monkeypatch.setenv(bootstrap.GC_FREEZE_ENV, "1")
    monkeypatch.setenv(bootstrap.GC_THRESHOLDS_ENV, "30000,15,15")
    initial_thresholds = gc.get_threshold()
    bootstrap.configure_serving_gc()
    with monkeypatch.context() as mp:
        mp.setattr(gc, "unfreeze", _forbid_unfreeze)
        bootstrap.restore_serving_gc()
    assert unfreeze_calls == 0
    assert gc.get_threshold() == initial_thresholds
