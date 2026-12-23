"""Keep a managed lease and its SGLang destination together across admin writes."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from serving.adapters.upstream_limiter import resolve_deployment_type
from serving.config import app_config, documents, nimbus_instances, nimbus_routes
from serving.config.offload_routes import (
    MODEL_OFFLOAD_ROUTE_SETTING_PREFIX,
    offload_route_setting_key,
)
from serving.nimbus_manager.contract import lease_path, managed_id
from serving.routing_runtime.errors import (
    RoutingConflictError,
    RoutingRuntimeError,
    RoutingValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from serving.config.app_config_store import AppConfigStore, ConfigRow


def _valid_model_id(model: Any) -> str | None:
    if not isinstance(model, dict):
        return None
    model_id = model.get("id")
    return model_id if isinstance(model_id, str) and model_id.strip() else None


def _routes(catalog: dict) -> Iterator[tuple[dict, dict]]:
    for model in catalog.get("models") or []:
        if _valid_model_id(model) is None:
            continue
        routes = model.get("route")
        if not isinstance(routes, list):
            continue
        for route in routes:
            if isinstance(route, dict) and route.get("admission") == "nimbus":
                yield model, route


def socket_models() -> dict[str, list[str]]:
    """Include disabled routes and pending catalog edits in the administrator's view."""
    result: dict[str, list[str]] = {}
    for model, route in _routes(documents.get("models", configured=True)):
        socket = route.get("admission_lease_socket")
        if not isinstance(socket, str) or not socket:
            continue
        models = result.setdefault(socket, [])
        if model["id"] not in models:
            models.append(model["id"])
    return result


def _bindings(catalog: dict) -> Iterator[tuple[str, str, str, dict]]:
    # Use the same identity as registration, including for disabled routes.
    from serving.servers.registry import _make_provider_id

    for model, route in _routes(catalog):
        instance_id = managed_id(route.get("admission_lease_socket"))
        if instance_id is not None:
            raw_meta = model.get("route_metadata")
            metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            if isinstance(route.get("route_metadata"), dict):
                metadata.update(route["route_metadata"])
            raw_kind = route.get("kind") or model.get("provider")
            kind = raw_kind if isinstance(raw_kind, str) else ""
            raw_url = route.get("base_url") or model.get("base_url")
            base_url = raw_url if isinstance(raw_url, str) else None
            raw_route_id = metadata.get("route_id")
            route_id = (
                raw_route_id
                if isinstance(raw_route_id, str) and raw_route_id
                else _make_provider_id(model["id"], kind, base_url or "")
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
    seen, owners = set(), {}
    for model_id, route_id, key, route in _bindings(catalog):
        if owners.setdefault(key, model_id) != model_id:
            raise ValueError("Managed Nimbus instances cannot be shared between models")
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


async def validate_catalog_write(
    tx: AppConfigStore,
    raw: str,
    *,
    updated_by: str | None = None,
    target: Mapping[str, ConfigRow] | None = None,
) -> None:
    """Guard both generations of bindings, including reset to an empty catalog."""
    from serving.config.nimbus_instances import SETTING_KEY, decode_document

    catalog = documents.parse(raw)
    runtime = nimbus_routes.decode(await tx.fetch_setting(nimbus_routes.SETTING_KEY))
    value = await tx.fetch_setting(SETTING_KEY)
    bindings = list(_bindings(catalog))
    if not runtime and not value and not bindings:
        return
    old = await _catalog(tx)
    if runtime:
        old_ids = {
            model_id
            for model in old.get("models") or []
            if (model_id := _valid_model_id(model)) is not None
        }
        new_ids = {
            model_id
            for model in catalog.get("models") or []
            if (model_id := _valid_model_id(model)) is not None
        }
        if (old_ids ^ new_ids) & runtime.keys():
            raise ValueError("Remove the Nimbus bindings before deleting or renaming the model")
    document = decode_document(value)
    await _validate_destinations(tx, catalog, runtime, document, target)

    previous = {(model, key) for model, _, key, _ in _bindings(old)}
    current = {(model, key) for model, _, key, _ in bindings}
    unlinked = {key for _, key in previous - current}
    if unlinked & {key for _, key in current}:
        raise ValueError("Cannot reassign a managed Nimbus instance to a different model")
    if not unlinked:
        return
    # Legacy catalog-only bindings lose their controls when their route goes
    # away. Remove the stopped process specification in this transaction too.
    if unlinked - document["instances"].keys():
        raise ValueError("Unknown managed Nimbus instance")
    try:
        await nimbus_instances.require_stopped(document, unlinked)
    except RoutingRuntimeError as exc:
        raise app_config.ConfigUpdateError(exc.status_code, exc.detail) from exc
    for key in unlinked:
        del document["instances"][key]
    document["revision"] += 1
    async with tx.connection() as conn:
        result = await conn.execute(
            "UPDATE site_settings SET value=$3, updated_at=NOW(), updated_by=$4 "
            "WHERE key=$1 AND value=$2",
            SETTING_KEY,
            value,
            json.dumps(document, allow_nan=False),
            updated_by,
        )
        if result != "UPDATE 1":
            raise app_config.ConfigUpdateError(409, "Nimbus instances changed. Reload first.")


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
        raise RoutingValidationError(str(exc)) from exc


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
            raise RoutingConflictError("Unlink the Nimbus instance from all catalog routes first")
    except ValueError as exc:
        raise RoutingValidationError(str(exc)) from exc


async def _managed_route(
    tx: AppConfigStore, model_id: str, route_id: str
) -> tuple[str, str] | None:
    for model, route, key, spec in _bindings(await _catalog(tx)):
        if (model, route) == (model_id, route_id):
            if not spec.get("base_url"):
                raise ValueError("Missing managed Nimbus destination")
            return key, spec["base_url"].rstrip("/")
    return None


async def matches_managed_override(
    tx: AppConfigStore, model_id: str, route_id: str, base_url: str, instance_id: str
) -> bool:
    """Allow the storage writer to preserve an existing catalog lease only."""
    try:
        return await _managed_route(tx, model_id, route_id) == (instance_id, base_url.rstrip("/"))
    except ValueError:
        return False


async def validate_override(
    tx: AppConfigStore, model_id: str, route_id: str, base_url: str, instance_id: str | None
) -> None:
    """A worker still serving its boot catalog cannot overwrite a new binding."""
    try:
        entry = await _managed_route(tx, model_id, route_id)
        runtime = nimbus_routes.decode(await tx.fetch_setting(nimbus_routes.SETTING_KEY))
    except ValueError as exc:
        raise RoutingValidationError(str(exc)) from exc
    if runtime and nimbus_routes.address(base_url) in nimbus_routes.engine_addresses(runtime):
        raise RoutingConflictError("Cannot bypass a runtime Nimbus lease")
    if entry is not None:
        key, url = entry
        if (not instance_id or key == instance_id) and base_url.rstrip("/") == url:
            return
        raise RoutingConflictError("Managed Nimbus route changed. Reload the catalog first.")
    if instance_id:
        raise RoutingConflictError("Managed Nimbus route was unlinked. Reload the catalog first.")


async def static_owners(
    tx: AppConfigStore, model_ids: set[str], instance_ids: set[str]
) -> tuple[set[str], set[tuple[str, str]]]:
    """Identify catalog models and legacy bindings retained across a restore."""
    catalog = await _catalog(tx)
    models = {
        model_id
        for model in catalog.get("models") or []
        if (model_id := _valid_model_id(model)) is not None
    }
    owners = {(model, key) for model, _, key, _ in _bindings(catalog) if key in instance_ids}
    return models & model_ids, owners


async def _validate_keys(conn: Any, ids: set[str]) -> None:
    from serving.adapters import dynamic_keys

    if not ids:
        return
    rows = await conn.fetch(
        "SELECT id FROM provider_api_keys WHERE provider='sglang' AND id=ANY($1::text[])",
        sorted(ids),
    )
    known = {row["id"] for row in rows}
    known.update(dynamic_keys.env_key_id(key) for key in dynamic_keys.env_key_candidates("sglang"))
    if not ids <= known:
        raise ValueError("Nimbus engine references an unknown SGLang API key")


async def _validate_destinations(
    tx: AppConfigStore,
    catalog: dict,
    models: dict,
    document: dict,
    target: Mapping[str, ConfigRow] | None = None,
) -> None:
    """Check both old-worker route sources on the same snapshot as the write."""
    from serving.config.app_config_registry import static_entry
    from serving.config.settings import VALID_ROLES
    from serving.servers.registry import _template_var, catalog_model_type

    engines = [e for data in models.values() for e in data["engines"]]
    routes = {e["route_id"] for e in engines}
    sockets = {e["admission_lease_socket"] for e in engines}
    addresses = nimbus_routes.engine_addresses(models)
    managed = {
        nimbus_routes.address(spec["engine_url"]): lease_path(key)
        for key, spec in document["instances"].items()
    }
    static = {
        model_id: model
        for model in catalog.get("models") or []
        if (model_id := _valid_model_id(model)) is not None
    }
    cloud, declared = set(), set()

    def check_route(route_id, base_url, socket=None):
        clean_url = base_url if isinstance(base_url, str) else None
        clean_route_id = route_id if isinstance(route_id, str) else None
        clean_socket = socket if isinstance(socket, str) else None
        address = nimbus_routes.address(clean_url) if clean_url else None
        if address in managed and managed[address] != clean_socket:
            raise ValueError("Cannot bypass a managed Nimbus lease")
        if (
            (clean_route_id is not None and clean_route_id in routes)
            or (clean_socket is not None and clean_socket in sockets)
            or (address is not None and address in addresses)
        ):
            raise ValueError("A runtime Nimbus engine conflicts with an existing route or override")

    for model_id, model in static.items():
        # Registration prefers type, but the adapter inherits model_type directly.
        if model_id in models and (
            catalog_model_type(model) != "chat" or model.get("model_type", "chat") != "chat"
        ):
            raise ValueError("Nimbus bindings require a chat model")
        raw_aliases = model.get("aliases")
        aliases = (
            [alias for alias in raw_aliases if isinstance(alias, str)]
            if isinstance(raw_aliases, list)
            else []
        )
        if any(alias in models for alias in aliases):
            raise ValueError("Nimbus bindings require the canonical model ID")
        raw_routes = model.get("route")
        route_list = raw_routes if isinstance(raw_routes, list) and raw_routes else [{}]
        for route in route_list:
            if not isinstance(route, dict):
                continue
            raw_url = route.get("base_url") or model.get("base_url")
            url = raw_url if isinstance(raw_url, str) else None
            if (ref := _template_var(url)) is not None:
                if target is None:
                    target = await tx.fetch_all()
                url = app_config._resolve(target, ref, static_entry(ref))
            metadata = (
                dict(model["route_metadata"])
                if isinstance(model.get("route_metadata"), dict)
                else {}
            )
            if isinstance(route.get("route_metadata"), dict):
                metadata.update(route["route_metadata"])
            leased = route.get("admission") == "nimbus"
            raw_socket = route.get("admission_lease_socket") if leased else None
            socket = raw_socket if isinstance(raw_socket, str) else None
            check_route(metadata.get("route_id"), url, socket)
            if leased:
                declared.add(model_id)
            else:
                try:
                    dep_type = resolve_deployment_type(
                        route.get("deployment_type") or model.get("deployment_type"), url
                    )
                except ValueError:
                    dep_type = None
                if dep_type == "provider_api":
                    cloud.add(model_id)

    async with tx.connection() as conn:
        rows = await conn.fetch(
            """SELECT model_id, route_id, base_url, deployment_type, TRUE AS candidate
                 FROM provider_route_candidates
               UNION ALL
               SELECT model_id, route_id, base_url, deployment_type, FALSE AS candidate
                 FROM provider_route_configs"""
        )
        overrides = {
            (row["model_id"], row["route_id"]): row["base_url"]
            for row in rows
            if not row["candidate"]
        }
        validate_bindings(catalog, document, overrides)
        # An exact override of a legacy admission route retains its lease.
        # Runtime candidates, by contrast, have no lease in an old worker.
        legacy = {(m, r): lease_path(key) for m, r, key, _ in _bindings(catalog)}
        for row in rows:
            socket = None if row["candidate"] else legacy.get((row["model_id"], row["route_id"]))
            check_route(row["route_id"], row["base_url"], socket)
            if (
                row["candidate"]
                and resolve_deployment_type(row["deployment_type"], row["base_url"])
                == "provider_api"
            ):
                cloud.add(row["model_id"])
        if not models:
            return
        await _validate_keys(conn, {e["api_key_id"] for e in engines if e["api_key_id"]})
        keys = [
            prefix + model_id
            for model_id in models
            for prefix in (
                "model_required_role:",
                "model_router_strategy:",
                MODEL_OFFLOAD_ROUTE_SETTING_PREFIX,
            )
        ]
        settings = {
            row["key"]: row["value"]
            for row in await conn.fetch(
                "SELECT key, value FROM site_settings WHERE key=ANY($1::text[])", keys
            )
        }
    for model_id, data in models.items():
        strategy = settings.get(f"model_router_strategy:{model_id}")
        if model_id not in static and (
            settings.get(f"model_required_role:{model_id}") not in VALID_ROLES
            or strategy not in ("fixed", "routewise")
        ):
            raise ValueError("Remove the Nimbus bindings before deleting or renaming the model")
        if strategy not in (None, "fixed", "routewise"):
            raise ValueError("A runtime Nimbus model needs a compatible cloud strategy")
        if data["active"] and offload_route_setting_key(model_id) in settings:
            raise ValueError("Clear the offload route before enabling Nimbus")
        if model_id not in cloud:
            raise ValueError("Nimbus requires a cloud route beside the local engines")
        if model_id in declared and data["engines"]:
            raise ValueError("Nimbus supports at most one local engine per model")
        if (
            data["active"]
            and model_id not in declared
            and not any(not e["disabled"] and e["weight"] > 0 for e in data["engines"])
        ):
            raise ValueError("Nimbus requires at least one enabled local engine")


async def validate_runtime_write(
    tx: AppConfigStore, models: dict, document: dict, *, require_bound: bool = False
) -> None:
    """Check model and process documents before committing an edit or restore."""
    try:
        nimbus_routes.validate_bindings(models, document)
        if not models and not (require_bound and document["instances"]):
            return
        catalog = await _catalog(tx)
        if require_bound:
            bound = {key for _, _, key, _ in _bindings(catalog)}
            bound.update(e["instance_id"] for data in models.values() for e in data["engines"])
            if document["instances"].keys() - bound:
                raise ValueError("Cannot restore an unbound managed Nimbus instance")
        await _validate_destinations(tx, catalog, models, document)
    except ValueError as exc:
        raise RoutingValidationError(str(exc)) from exc
