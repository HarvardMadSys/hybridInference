"""Stored routing row readers and PostgreSQL model strategy snapshots."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Self

from serving.config import nimbus_instances, nimbus_routes, revisions
from serving.config.disabled_providers import DisabledProviderResolver
from serving.config.offload_routes import offload_route_setting_key
from serving.config.route_states import RouteStateResolver
from serving.config.settings import VALID_ROLES
from serving.config.weight_overrides import WeightOverrideResolver
from serving.utils.logging import get_logger

from .errors import RoutingConflictError, RoutingUnavailableError

logger = get_logger(__name__)

__all__ = [
    "MODEL_REQUIRED_ROLE_SETTING_PREFIX",
    "MODEL_ROUTER_STRATEGIES",
    "MODEL_ROUTER_STRATEGY_SETTING_PREFIX",
    "PROVIDERS_SCOPE",
    "RoutingModelSnapshot",
    "StoredModelRoutes",
    "candidate_restore_sort_key",
    "model_id_from_required_role_setting_key",
    "model_id_from_strategy_setting_key",
    "model_required_role_setting_key",
    "model_strategy_setting_key",
    "normalize_runtime_model_pricing",
    "read_stored_model_routes",
]

#: The counter that provider definitions, provider keys and env-key state share.
PROVIDERS_SCOPE = "@providers"
MODEL_ROUTER_STRATEGY_SETTING_PREFIX = "model_router_strategy:"
MODEL_REQUIRED_ROLE_SETTING_PREFIX = "model_required_role:"
MODEL_ROUTER_STRATEGIES = {"fixed", "routewise"}


def model_strategy_setting_key(model_id: str) -> str:
    """Return the site_settings key storing *model_id*'s router strategy override."""
    return f"{MODEL_ROUTER_STRATEGY_SETTING_PREFIX}{model_id}"


def model_id_from_strategy_setting_key(key: str) -> str | None:
    """Return the canonical model id from a router strategy setting key, if matching."""
    if not key.startswith(MODEL_ROUTER_STRATEGY_SETTING_PREFIX):
        return None
    model_id = key[len(MODEL_ROUTER_STRATEGY_SETTING_PREFIX) :]
    return model_id or None


def model_required_role_setting_key(model_id: str) -> str:
    """Return the site_settings key storing *model_id*'s required role."""
    return f"{MODEL_REQUIRED_ROLE_SETTING_PREFIX}{model_id}"


def model_id_from_required_role_setting_key(key: str) -> str | None:
    """Return the canonical model id from a required-role setting key, if matching."""
    if not key.startswith(MODEL_REQUIRED_ROLE_SETTING_PREFIX):
        return None
    model_id = key[len(MODEL_REQUIRED_ROLE_SETTING_PREFIX) :]
    return model_id or None


def normalize_runtime_model_pricing(raw: Any) -> dict[str, str]:
    """Validate and normalize runtime model pricing into a string map."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("runtime model pricing must be a JSON object") from exc
    if not isinstance(raw, Mapping):
        raise ValueError("runtime model pricing is required")

    required_keys = ("prompt", "completion")
    missing = [key for key in required_keys if key not in raw]
    if missing:
        raise ValueError(f"runtime model pricing missing: {', '.join(missing)}")

    pricing: dict[str, str] = {}
    for key, value in raw.items():
        key_text = str(key).strip()
        value_text = str(value).strip()
        if not key_text:
            raise ValueError("runtime model pricing keys must not be blank")
        try:
            parsed = float(value_text)
        except ValueError as exc:
            raise ValueError(f"runtime model pricing.{key_text} must be numeric") from exc
        if not math.isfinite(parsed) or parsed < 0:
            raise ValueError(
                f"runtime model pricing.{key_text} must be a non-negative finite number"
            )
        pricing[key_text] = value_text
    return pricing


def candidate_restore_sort_key(row: Mapping[str, Any]) -> tuple[str, bool, str]:
    """Order stored candidate rows so pricing-bearing seed routes restore first."""
    try:
        normalize_runtime_model_pricing(row.get("pricing"))
        missing_runtime_pricing = False
    except ValueError:
        missing_runtime_pricing = True
    return (
        str(row["model_id"]),
        missing_runtime_pricing,
        str(row["route_id"]),
    )


@dataclass
class StoredModelRoutes:
    """One model's routing rows, as one read of the store holds them."""

    candidates: list[dict[str, Any]]
    configs: dict[str, dict[str, Any]]
    capability_rows: list[dict[str, Any]]
    strategy: str | None = None
    required_role: str | None = None
    nimbus: dict[str, Any] | None = None


async def read_stored_model_routes(op_store: Any) -> dict[str, StoredModelRoutes]:
    """Read every model's routing rows in one pass, by model id.

    A synchronizer passes a store bound to one snapshot, so the rows of every
    model it reconciles agree with each other and with the counters it read.
    """
    stored: dict[str, StoredModelRoutes] = {}

    def rows_for(model_id: str) -> StoredModelRoutes:
        return stored.setdefault(model_id, StoredModelRoutes([], {}, []))

    for row in sorted(
        await op_store.list_all_provider_route_candidates(), key=candidate_restore_sort_key
    ):
        rows_for(str(row["model_id"])).candidates.append(row)
    for row in await op_store.list_all_provider_route_configs():
        rows_for(str(row["model_id"])).configs[str(row["route_id"])] = row
    for row in await op_store.list_all_route_capability_overrides():
        rows_for(str(row["model_id"])).capability_rows.append(row)
    for row in await op_store.list_settings():
        key, value = str(row["key"]), str(row["value"])
        if key == nimbus_routes.SETTING_KEY:
            for model_id, model in nimbus_routes.decode(value).items():
                rows_for(model_id).nimbus = model
            continue
        model_id = model_id_from_strategy_setting_key(key)
        if model_id is not None:
            if value in MODEL_ROUTER_STRATEGIES:
                rows_for(model_id).strategy = value
            continue
        model_id = model_id_from_required_role_setting_key(key)
        if model_id is not None and value in VALID_ROLES:
            rows_for(model_id).required_role = value
    return stored


async def _read_scope(conn: Any, model_id: str) -> dict[str, int]:
    rows = await conn.fetch(
        "SELECT model_id, revision FROM routing_config_revisions WHERE model_id = ANY($1::text[])",
        [model_id, PROVIDERS_SCOPE],
    )
    return {row["model_id"]: row["revision"] for row in rows}


@dataclass(frozen=True)
class RoutingModelSnapshot:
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
    async def read(cls, store: Any, op_store: Any, model_id: str) -> Self:
        """Read the revision and all mutable routing inputs without touching a live cache."""
        keys = [
            nimbus_instances.SETTING_KEY,
            nimbus_routes.SETTING_KEY,
            model_strategy_setting_key(model_id),
            model_required_role_setting_key(model_id),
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
                # Detach transaction-bound stores before releasing the connection.
                weights._store = None
                states._store = None
                providers._store = None
                settings = await conn.fetch(
                    "SELECT key, value FROM site_settings WHERE key = ANY($1::text[])", keys
                )
                configs = await bound.list_provider_route_configs_for_model(model_id)
                return cls(
                    model_id,
                    version,
                    await _read_scope(conn, model_id),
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
            raise RoutingUnavailableError("Could not read the current routes. Retry.") from exc

    async def model_revision(self, conn: Any, *, lock: bool = False) -> tuple[str, int | None]:
        """Identify the exact committed write a failed publication may undo."""
        version, _ = (
            await revisions.lock_version(conn, "routing")
            if lock
            else await revisions.read_version(conn, "routing")
        )
        if version is None:
            raise RoutingUnavailableError("Missing routing revision")
        return version.epoch, (await _read_scope(conn, self.model_id)).get(self.model_id)

    async def lock_for_write(self, conn: Any) -> None:
        """Fence all routing triggers, including inserts of previously absent overrides."""
        current, _ = await revisions.lock_version(conn, "routing")
        if current == self.version:
            return
        # Unrelated model edits can advance the source without affecting this switch.
        if (
            current is None
            or current.epoch != self.version.epoch
            or await _read_scope(conn, self.model_id) != self.scope
        ):
            raise RoutingConflictError("Routing changed. Reload before saving.")
