"""A full garbage collection leaves out what lives as long as the gateway, and nothing else."""

from __future__ import annotations

import gc
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from serving.servers import app as app_module


class Node:
    """An object that only the collector frees: it refers to itself."""

    def __init__(self) -> None:
        self.itself = self


async def test_only_what_was_loaded_before_the_services_is_out_of_reach_while_serving(monkeypatch):
    loaded = [Node() for _ in range(1000)]
    services = SimpleNamespace()

    async def initialize():
        services.router = Node()
        return services

    monkeypatch.setattr(app_module.bootstrap, "initialize", initialize)
    monkeypatch.setattr(app_module.bootstrap, "shutdown", AsyncMock())
    monkeypatch.setattr(app_module.bootstrap, "start_batch_scheduler", lambda *_: None)
    before = gc.get_freeze_count()

    async with app_module.lifespan(FastAPI()):
        walked = {id(obj) for obj in gc.get_objects()}
        assert not any(id(node) in walked for node in loaded)
        # Admin replaces a router. RouteWise waits for the collector to free the old one.
        first = weakref.ref(services.router)
        services.router = None
        gc.collect()
        assert first() is None

    assert gc.get_freeze_count() <= before


async def test_a_start_that_fails_gives_everything_back(monkeypatch):
    monkeypatch.setattr(
        app_module.bootstrap, "initialize", AsyncMock(side_effect=RuntimeError("no database"))
    )
    before = gc.get_freeze_count()
    with pytest.raises(RuntimeError, match="no database"):
        async with app_module.lifespan(FastAPI()):
            pass
    assert gc.get_freeze_count() <= before
