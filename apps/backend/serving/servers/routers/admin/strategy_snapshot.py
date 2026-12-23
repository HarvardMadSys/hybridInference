"""HTTP boundary adapter over RoutingModelSnapshot for interactive Admin writes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from serving.routing_runtime import RoutingModelSnapshot, RoutingRuntimeError

if TYPE_CHECKING:
    from serving.config import revisions
    from serving.config.disabled_providers import DisabledProviderResolver
    from serving.config.route_states import RouteStateResolver
    from serving.config.weight_overrides import WeightOverrideResolver


@dataclass(frozen=True)
class StrategySnapshot:
    """Read once before validation. Only the write transaction takes a lock."""

    model_id: str
    version: revisions.SourceVersion
    scope: dict[str, int]
    settings: dict[str, str]
    candidates: list[dict[str, Any]]
    configs: dict[str, dict[str, Any]]
    capabilities: list[dict[str, Any]]
    weights: WeightOverrideResolver
    states: RouteStateResolver
    providers: DisabledProviderResolver
    _raw: RoutingModelSnapshot

    @classmethod
    async def read(cls, store: Any, op_store: Any, model_id: str) -> StrategySnapshot:
        """Read the revision and all mutable routing inputs, mapping failures to HTTP 503."""
        try:
            raw = await RoutingModelSnapshot.read(store, op_store, model_id)
        except RoutingRuntimeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        return cls(
            model_id=raw.model_id,
            version=raw.version,
            scope=raw.scope,
            settings=raw.settings,
            candidates=raw.candidates,
            configs=raw.configs,
            capabilities=raw.capabilities,
            weights=raw.weights,
            states=raw.states,
            providers=raw.providers,
            _raw=raw,
        )

    async def model_revision(self, conn: Any, *, lock: bool = False) -> tuple[str, int | None]:
        """Identify the exact committed write a failed publication may undo."""
        try:
            return await self._raw.model_revision(conn, lock=lock)
        except RoutingRuntimeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    async def lock_for_write(self, conn: Any) -> None:
        """Fence all routing triggers, converting revision conflicts to HTTP 409."""
        try:
            await self._raw.lock_for_write(conn)
        except RoutingRuntimeError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
