"""Keep a managed lease and its SGLang destination together across admin writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from serving.config import app_config, documents
from serving.nimbus_manager.contract import lease_path, managed_id

if TYPE_CHECKING:
    from collections.abc import Iterator

    from serving.config.app_config_store import AppConfigStore


def _routes(catalog: dict) -> Iterator[tuple[dict, dict]]:
    for model in catalog.get("models") or []:
        if not isinstance(model, dict):
            continue
        for route in model.get("route") or []:
            if isinstance(route, dict) and route.get("admission") == "nimbus":
                yield model, route


def socket_models() -> dict[str, list[str]]:
    """Include disabled routes and pending catalog edits in the administrator's view."""
    result: dict[str, list[str]] = {}
    for model, route in _routes(documents.get("models", configured=True)):
        models = result.setdefault(route["admission_lease_socket"], [])
        if model["id"] not in models:
            models.append(model["id"])
    return result


def _bindings(catalog: dict) -> Iterator[tuple[str, str, str, dict]]:
    # Use the same identity as registration, including for disabled routes.
    from serving.servers.registry import _make_provider_id

    for model, route in _routes(catalog):
        instance_id = managed_id(route.get("admission_lease_socket"))
        if instance_id is not None:
            metadata = dict(model.get("route_metadata") or {})
            if isinstance(route.get("route_metadata"), dict):
                metadata.update(route["route_metadata"])
            kind = route.get("kind") or model.get("provider")
            base_url = route.get("base_url") or model.get("base_url")
            route_id = str(
                metadata.get("route_id") or _make_provider_id(model["id"], kind, base_url)
            )
            yield model["id"], route_id, instance_id, {**route, "base_url": base_url}


def validate_target(instance_id: str, base_url: str, document: dict) -> None:
    """Check the complete destination, not just its host, before any provider probe."""
    spec = document["instances"].get(instance_id)
    if spec is None:
        raise ValueError("Unknown managed Nimbus instance")
    if not isinstance(base_url, str) or base_url.rstrip("/") != spec["engine_url"] + "/v1":
        raise ValueError("Managed Nimbus base_url must match the instance engine URL plus /v1")


def validate_bindings(
    catalog: dict, document: dict, overrides: dict[tuple[str, str], str] | None = None
) -> None:
    """Validate references against the same snapshot as the catalog write."""
    seen = set()
    for model_id, route_id, key, route in _bindings(catalog):
        if route["admission_lease_socket"] != lease_path(key):
            raise ValueError("Use the canonical managed Nimbus lease socket path")
        if (model_id, route_id) in seen:
            raise ValueError("Managed Nimbus routes of a model need distinct route IDs")
        seen.add((model_id, route_id))
        validate_target(key, route.get("base_url"), document)
        override = (overrides or {}).get((model_id, route_id))
        if override is not None and override.rstrip("/") != route["base_url"].rstrip("/"):
            raise ValueError(
                f"Reset the conflicting provider override for {model_id} / {route_id} "
                "before binding this Nimbus instance"
            )


async def validate_catalog_write(tx: AppConfigStore, raw: str) -> None:
    """The app-config transaction serializes this check with instance edits."""
    catalog = documents.parse(raw)
    models = {model_id for model_id, *_ in _bindings(catalog)}
    if not models:
        return
    from serving.config.nimbus_instances import SETTING_KEY, decode_document

    async with tx.connection() as conn:
        value = await conn.fetchval("SELECT value FROM site_settings WHERE key = $1", SETTING_KEY)
        rows = await conn.fetch(
            "SELECT model_id, route_id, base_url FROM provider_route_configs "
            "WHERE model_id = ANY($1::text[])",
            sorted(models),
        )
    overrides = {(r["model_id"], r["route_id"]): r["base_url"] for r in rows}
    validate_bindings(catalog, decode_document(value), overrides)


async def _catalog(tx: AppConfigStore) -> dict[str, Any]:
    catalog = documents.parse(await app_config.transaction_document(tx, "MODEL_CATALOG"))
    if any(managed_id(route.get("admission_lease_socket")) for _, route in _routes(catalog)):
        documents.check("models", catalog, in_force=True)
    return catalog


async def validate_restored_bindings(
    tx: AppConfigStore, document: dict, overrides: dict[tuple[str, str], str] | None = None
) -> None:
    """Refuse a backup pointing at a missing or different managed engine."""
    try:
        catalog = await _catalog(tx)
        validate_bindings(catalog, document, overrides)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def validate_instance_change(tx: AppConfigStore, before: dict, after: dict) -> None:
    """Only unbound engines can move or disappear. Include pending and disabled routes."""
    new = after["instances"]
    changed = {
        key
        for key, spec in before["instances"].items()
        if key not in new or new[key]["engine_url"] != spec["engine_url"]
    }
    if not changed:
        return
    try:
        catalog = await _catalog(tx)
        if any(key in changed for _, _, key, _ in _bindings(catalog)):
            raise HTTPException(409, "Unlink the Nimbus instance from all catalog routes first")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


async def validate_override(
    tx: AppConfigStore, model_id: str, route_id: str, base_url: str, instance_id: str | None
) -> None:
    """A worker still serving its boot catalog cannot overwrite a new binding."""
    try:
        catalog = await _catalog(tx)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    for model, route, key, spec in _bindings(catalog):
        if (model, route) == (model_id, route_id):
            if (not instance_id or key == instance_id) and (
                base_url.rstrip("/") == spec["base_url"].rstrip("/")
            ):
                return
            raise HTTPException(409, "Managed Nimbus route changed. Reload the catalog first.")
    if instance_id:
        raise HTTPException(409, "Managed Nimbus route was unlinked. Reload the catalog first.")
