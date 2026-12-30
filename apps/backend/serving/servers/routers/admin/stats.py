"""Admin routing-info endpoint."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from serving.routing_runtime.view import resolve_readonly_routing_snapshot
from serving.servers.deps import (
    get_router,
    get_services,
    verify_admin_access,
)

router = APIRouter(prefix="/admin")


@router.get("/routing")
async def admin_get_routing(
    router_exec=Depends(get_router),
    services=Depends(get_services),
    _admin_id: str = Depends(verify_admin_access),
) -> dict[str, Any]:
    """Return all routing information for an authenticated administrator."""
    routing_info = {}
    snapshot = resolve_readonly_routing_snapshot(services, router_exec)
    if snapshot is not None:
        for model_id, view in snapshot.chat_entries():
            routing_info[model_id] = [
                {
                    "provider": ep.config.provider,
                    "base_url": ep.config.base_url,
                    "weight": f"{ep.configured_weight * 100:.0f}%",
                }
                for ep in view.active_endpoints
            ]
    else:
        for model_id, route in router_exec.routes.items():
            routing_info[model_id] = [
                {
                    "provider": adapter.config.provider,
                    "base_url": adapter.config.base_url,
                    "weight": f"{weight * 100:.0f}%",
                }
                for adapter, weight in route.adapters
            ]

    response: dict[str, Any] = {
        "routes": routing_info,
        "description": "Weight distribution for each model.",
    }
    if services.routing_manager:
        response["manager_status"] = services.routing_manager.get_status()
    return response
