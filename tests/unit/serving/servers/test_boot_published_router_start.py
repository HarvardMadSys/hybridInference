"""Startup must leave unpublished managed routes idle."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from serving.servers import bootstrap
from serving.servers.registry import ModelRegistrationInfo
from tests.fixtures.routing_runtime import make_catalog_endpoint

if TYPE_CHECKING:
    from routing.routers import FixedRouter

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_only_live_routewise_owners_start_after_publication(
    monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """A staged bundle cannot start an uncalibrated owner or suppress a live peer."""
    from serving.shared_spend import mode as spend_mode

    monkeypatch.setattr(bootstrap, "_load_app_config", AsyncMock())
    monkeypatch.setattr(bootstrap, "require_schema", AsyncMock())
    monkeypatch.setattr(spend_mode, "load", AsyncMock(return_value="local"))
    monkeypatch.setattr(bootstrap, "require_accounting_schema", AsyncMock())
    monkeypatch.setattr(bootstrap.app_config, "start_refresh", lambda: None)

    def owner() -> MagicMock:
        instance = MagicMock(spec=RouteWiseRouter)
        instance.config = RouteWiseConfig()
        instance.start = AsyncMock(return_value=True)
        instance.stop = AsyncMock()
        instance.attach_operational_store = MagicMock()
        return instance

    live_rw = owner()
    staged_rw = live_rw if shared else owner()
    live_ep = make_catalog_endpoint("r-live", 15331, model_id="live-rw")
    staged_ep = make_catalog_endpoint("r-staged", 15332, model_id="staged-rw")

    async def _fake_init_router_and_models(router: FixedRouter, *_args: Any, **_kwargs: Any) -> Any:
        router.register_route("live-rw", [(live_ep, 1.0)], published=True)
        router.register_route("staged-rw", [(staged_ep, 1.0)], published=False)
        return {}, [
            ModelRegistrationInfo(model_id="live-rw", aliases=[], router="routewise"),
            ModelRegistrationInfo(model_id="staged-rw", aliases=[], router="routewise"),
        ]

    registry = MagicMock()
    registry.get_router_name.return_value = "routewise"
    registry._cache = {"live-rw": live_rw, "staged-rw": staged_rw}
    registry.get_router.side_effect = registry._cache.__getitem__
    registry.get_cached_router.side_effect = registry._cache.get
    registry.has_model.side_effect = lambda mid: mid in {"live-rw", "staged-rw"}
    registry.configured_model_ids.return_value = ["live-rw", "staged-rw"]
    registry.registered_models.return_value = {
        "live-rw": "RouteWiseRouter",
        "staged-rw": "RouteWiseRouter",
    }
    registry.managed_routers.return_value = [live_rw] if shared else [live_rw, staged_rw]
    registry.runtime_override_for_router.return_value = None

    with (
        patch("serving.servers.bootstrap._init_db_pools", return_value=None),
        patch(
            "serving.servers.bootstrap._init_router_and_models",
            side_effect=_fake_init_router_and_models,
        ),
        patch("serving.servers.bootstrap._apply_routing_manager", return_value=None),
        patch("serving.servers.bootstrap.ModelRouterRegistry", return_value=registry),
        patch("serving.servers.bootstrap._bootstrap_routewise_from_logs", new=AsyncMock()),
    ):
        services = await bootstrap.initialize()

    live_rw.start.assert_awaited_once()
    if not shared:
        staged_rw.start.assert_not_awaited()
    assert services.managed_routers == [live_rw]
