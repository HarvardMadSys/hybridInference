"""HTTP boundary adapter over RoutingModelSnapshot for interactive Admin writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

from fastapi import HTTPException

from serving.config import app_config
from serving.routing_runtime.errors import RoutingRuntimeError
from serving.routing_runtime.snapshot import RoutingModelSnapshot

if TYPE_CHECKING:
    from serving.config.app_config_store import AppConfigStore


def require_config_store() -> AppConfigStore:
    """The configuration store, whose connections every route edit reads and writes on."""
    store = app_config.attached_store()
    if store is None:
        raise HTTPException(
            503, "Configuration storage is unavailable: the database is not connected."
        )
    return store


class StrategySnapshot(RoutingModelSnapshot):
    """Read once before validation, translating domain snapshot errors into HTTPException."""

    @classmethod
    async def read(cls, store: Any, op_store: Any, model_id: str) -> Self:
        """Read the revision and all mutable routing inputs, mapping failures to HTTP 503."""
        try:
            return await super().read(store, op_store, model_id)
        except RoutingRuntimeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async def model_revision(self, conn: Any, *, lock: bool = False) -> tuple[str, int | None]:
        """Identify the exact committed write a failed publication may undo."""
        try:
            return await super().model_revision(conn, lock=lock)
        except RoutingRuntimeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async def lock_for_write(self, conn: Any) -> None:
        """Fence all routing triggers, converting revision conflicts to HTTP 409."""
        try:
            await super().lock_for_write(conn)
        except RoutingRuntimeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
