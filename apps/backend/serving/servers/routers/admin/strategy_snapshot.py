"""PostgreSQL inputs to one interactive model strategy change."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from serving.config import nimbus_instances, nimbus_routes, revisions
from serving.config.disabled_providers import DisabledProviderResolver
from serving.config.offload_routes import offload_route_setting_key
from serving.config.route_states import RouteStateResolver
from serving.config.routing_sync import PROVIDERS
from serving.config.weight_overrides import WeightOverrideResolver
from serving.utils.logging import get_logger

logger = get_logger(__name__)


async def _scope(conn, model_id: str) -> dict[str, int]:
    rows = await conn.fetch(
        "SELECT model_id, revision FROM routing_config_revisions WHERE model_id = ANY($1::text[])",
        [model_id, PROVIDERS],
    )
    return {row["model_id"]: row["revision"] for row in rows}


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

    @classmethod
    async def read(cls, store, op_store, model_id: str) -> StrategySnapshot:
        """Read the revision and all mutable routing inputs without touching a live cache."""
        keys = [
            nimbus_instances.SETTING_KEY,
            nimbus_routes.SETTING_KEY,
            f"model_router_strategy:{model_id}",
            f"model_required_role:{model_id}",
            offload_route_setting_key(model_id),
        ]
        try:
            async with (
                store.connection() as conn,
                conn.transaction(isolation="repeatable_read", readonly=True),
            ):
                version, _ = await revisions.read_version(conn, "routing")
                if version is None:
                    raise RuntimeError("Missing routing revision")
                bound = op_store.on_connection(conn)
                weights = WeightOverrideResolver(bound)
                states = RouteStateResolver(bound)
                providers = DisabledProviderResolver(bound)
                await weights.get_for_model(model_id)
                await states.load_all()
                await providers.load_all()
                settings = await conn.fetch(
                    "SELECT key, value FROM site_settings WHERE key = ANY($1::text[])", keys
                )
                configs = await bound.list_provider_route_configs_for_model(model_id)
                return cls(
                    model_id,
                    version,
                    await _scope(conn, model_id),
                    {row["key"]: row["value"] for row in settings},
                    await bound.list_provider_route_candidates_for_model(model_id),
                    {row["route_id"]: row for row in configs},
                    await bound.list_route_capability_overrides_for_model(model_id),
                    weights,
                    states,
                    providers,
                )
        except Exception as exc:
            logger.warning("Cannot read strategy snapshot for model=%s", model_id, exc_info=True)
            raise HTTPException(503, "Could not read the current routes. Retry.") from exc

    async def model_revision(self, conn, *, lock: bool = False) -> tuple[str, int | None]:
        """Identify the exact committed write a failed publication may undo."""
        version, _ = (
            await revisions.lock_version(conn, "routing")
            if lock
            else await revisions.read_version(conn, "routing")
        )
        return version.epoch, (await _scope(conn, self.model_id)).get(self.model_id)

    async def lock_for_write(self, conn) -> None:
        """Fence all routing triggers, including inserts of previously absent overrides."""
        current, _ = await revisions.lock_version(conn, "routing")
        if current == self.version:
            return
        # Unrelated model edits can advance the source without affecting this switch.
        if current.epoch != self.version.epoch or await _scope(conn, self.model_id) != self.scope:
            raise HTTPException(409, "Routing changed. Reload before saving.")
