"""Configure SGLang admission processes without tying them to gateway workers."""

import json
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.audit import AuditActor, AuditTarget
from serving.config import app_config, nimbus_catalog, nimbus_routes
from serving.config.nimbus_instances import (
    SETTING_KEY,
    decode_document,
    manager_state,
)
from serving.nimbus_manager.contract import (
    lease_path,
    managed_id,
    normalize_engine_url,
    runtime_dir,
    validate_document,
)
from serving.schemas_admin import SaveNimbusInstanceRequest, SaveNimbusModelRequest
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    AppServices,
    get_admin_audit_actor,
    get_operational_store,
    get_services,
    model_router_transition_lock,
    verify_admin_access,
)
from serving.servers.routers.admin import provider_routes
from serving.servers.routers.admin.provider_routes import _validate_base_url
from serving.servers.routers.admin.reauthentication import ask_then_confirm_administrator
from serving.utils.admin_upstreams import private_upstreams_allowed

router = APIRouter(prefix="/admin/nimbus", tags=["admin"])
_CONFLICT = "Nimbus settings changed. Reload before saving."
_UNKNOWN = {
    "state": "unknown",
    "pid": None,
    "uptime_sec": None,
    "restart_count": 0,
    "draining_requests": None,
    "error_code": None,
    "error_summary": None,
    "router_state": None,
}


def _current(doc: dict, state: dict | None) -> bool:
    return bool(
        state and (doc["epoch"], doc["revision"]) == (state.get("epoch"), state.get("revision"))
    )


async def _settings(store, op_store, strategy_key: str | None) -> dict[str, str]:
    """Read both documents and the cloud strategy at one committed revision."""
    keys = [SETTING_KEY, nimbus_routes.SETTING_KEY]
    if strategy_key:
        keys.append(strategy_key)
    if store is None:
        if op_store is None:
            return {}
        return {key: row["value"] for key in keys if (row := await op_store.get_setting(key))}
    async with store.connection() as conn:
        rows = await conn.fetch(
            "SELECT key, value FROM site_settings WHERE key = ANY($1::text[])", keys
        )
    return {row["key"]: row["value"] for row in rows}


def _committed_strategy(
    services: AppServices,
    model_id: str,
    entries: dict,
    stored_strategy: str | None,
) -> str | None:
    """Resolve the model's committed strategy from PostgreSQL settings before worker memory."""
    entry = entries.get(model_id)
    if entry is not None and entry["active"]:
        return "nimbus"
    if stored_strategy in ("fixed", "routewise"):
        return stored_strategy
    if getattr(services, "router", None) is None:
        return None
    return provider_routes._strategy_for_model(services, model_id)


async def _sync_worker_for_validation(
    services: AppServices,
    op_store,
    model_id: str,
    current_strategy: str | None,
    target_strategy: str,
    remote_strategy: str,
) -> None:
    """Bring a lagging worker to the committed routing and weight state before validation."""
    if getattr(services, "router", None) is None:
        return
    if (sync := getattr(services, "routing_sync", None)) is not None:
        await sync.refresh()
        if model_id in sync.failed:
            raise HTTPException(409, _CONFLICT)
    if target_strategy == "routewise" or (
        target_strategy == "nimbus" and remote_strategy == "routewise"
    ):
        weight_resolver = getattr(services, "weight_override_resolver", None)
        load_all = getattr(weight_resolver, "load_all", None)
        if callable(load_all):
            await load_all()
    if (
        current_strategy is not None
        and op_store is not None
        and model_id in services.router.routes
        and provider_routes._strategy_for_model(services, model_id) != current_strategy
    ):
        async with model_router_transition_lock(services, model_id):
            if provider_routes._strategy_for_model(services, model_id) != current_strategy:
                stored = await provider_routes.read_stored_model_routes(op_store)
                await provider_routes.reconcile_model_from_store(
                    services, op_store, model_id, stored.get(model_id)
                )
        if provider_routes._strategy_for_model(services, model_id) != current_strategy:
            raise HTTPException(409, _CONFLICT)


@router.get("/instances")
async def list_instances(
    model_id: str | None = None,
    _admin: str = Depends(verify_admin_access),
    services: AppServices = Depends(get_services),
    op_store=Depends(get_operational_store),
) -> dict:
    """List configured instances, process status for the same version, and external sockets."""
    strategy_key = provider_routes._model_strategy_setting_key(model_id) if model_id else None
    settings = await _settings(app_config.attached_store(), op_store, strategy_key)
    stored_strategy = settings.get(strategy_key) if strategy_key else None
    doc = decode_document(settings.get(SETTING_KEY))
    entries = nimbus_routes.decode(settings.get(nimbus_routes.SETTING_KEY))
    models = nimbus_catalog.socket_models()
    for owner, entry in entries.items():
        for engine in entry["engines"]:
            models.setdefault(engine["admission_lease_socket"], []).append(owner)
    model = None
    strategy = stored_strategy
    if model_id is not None:
        entry = entries.get(model_id)
        model = entry or provider_routes.nimbus_model_defaults(services, model_id)
        strategy = _committed_strategy(services, model_id, entries, stored_strategy)
        if entry is None and strategy != "nimbus":
            model = {**model, "active": False}
        models = {path: names for path, names in models.items() if model_id in names}
    state = await manager_state()
    current = _current(doc, state)
    statuses = state["instances"] if current else {}
    return {
        "model": model,
        "strategy": strategy,
        "epoch": doc["epoch"],
        "revision": doc["revision"],
        "runtime_dir": str(runtime_dir()),
        "kv_endpoint_required": not private_upstreams_allowed(),
        "manager_reachable": state is not None,
        "manager_applied": current,
        "instances": [
            {
                **spec,
                **{
                    field: statuses.get(key, {}).get(field, default)
                    for field, default in _UNKNOWN.items()
                },
                "instance_id": key,
                "lease_socket": lease_path(key),
                "models": models.get(lease_path(key), []),
            }
            for key, spec in sorted(doc["instances"].items())
            if model_id is None or lease_path(key) in models
        ],
        "external_sockets": [
            {"path": path, "models": names}
            for path, names in sorted(models.items())
            if managed_id(path) is None
        ],
    }


async def require_stopped(document: dict, removed: set[str]) -> None:
    """Keep every draining child addressable until this exact revision has stopped it."""
    if not removed:
        return
    if any(document["instances"][key]["enabled"] for key in removed):
        raise HTTPException(409, "Stop the Nimbus instances before removing them.")
    state = await manager_state()
    if (
        state is None
        or not _current(document, state)
        or any(state["instances"].get(key, {}).get("state") != "stopped" for key in removed)
    ):
        raise HTTPException(
            409, "Wait for the Nimbus manager to confirm the instances have stopped."
        )


def _require_kv_endpoint(spec: dict) -> None:
    if not spec["kv_events_endpoint"] and not private_upstreams_allowed():
        raise HTTPException(
            422, "Specify a public TCP KV events endpoint when private networks are disabled."
        )


async def validate_upstreams(spec: dict) -> None:
    """Use the same metadata and private network restrictions as an admin route edit."""
    _require_kv_endpoint(spec)
    await _validate_base_url(spec["engine_url"])
    if endpoint := spec["kv_events_endpoint"]:
        await _validate_base_url("http://" + endpoint.removeprefix("tcp://"))


class _Writer:
    """Keep DNS, confirmation and manager I/O outside the catalog write lock."""

    def __init__(
        self,
        request: Request,
        admin_id: str = Depends(verify_admin_access),
        actor: AuditActor = Depends(get_admin_audit_actor),
        op_store=Depends(get_operational_store),
    ):
        self.request = request
        self.admin_id = admin_id
        self.actor = actor
        self.store = op_store

    async def snapshot(
        self, expected_epoch: str, expected_revision: int, strategy_key: str | None = None
    ):
        """Read the shared version used by model edits and by process controls."""
        store = app_config.attached_store()
        if self.store is None or store is None:
            raise HTTPException(503, "Nimbus configuration needs a database.")
        settings = await _settings(store, self.store, strategy_key)
        before = decode_document(settings.get(SETTING_KEY))
        if (expected_epoch, expected_revision) != (before["epoch"], before["revision"]):
            raise HTTPException(409, _CONFLICT)
        return store, settings, before

    async def publish(self, conn, raw: str | None, doc: dict):
        """Fence changes from any worker on the same version, including stop/restart."""
        bound = self.store.on_connection(conn)
        if not await bound.compare_and_set_setting(
            SETTING_KEY, raw, json.dumps(doc, allow_nan=False), "json", self.admin_id
        ):
            raise HTTPException(409, _CONFLICT)
        return bound

    async def change(
        self,
        key: str,
        action: str,
        expected_epoch: str,
        expected_revision: int,
        *,
        payload: SaveNimbusInstanceRequest | None = None,
        force: bool = False,
        force_pid: int | None = None,
    ) -> dict:
        """Validate bindings and commit the document and audit entry together, then notify."""
        store, settings, before = await self.snapshot(expected_epoch, expected_revision)
        instances = before["instances"].copy()
        if key not in instances:
            raise HTTPException(404, "Unknown managed Nimbus instance.")
        old = instances.get(key, {})
        if force and (force_pid is None or force_pid <= 0):
            raise HTTPException(422, "Force Stop and Force Restart require the current process ID.")
        if payload:
            instances[key] = payload.model_dump(exclude={"expected_epoch", "expected_revision"})
            instances[key]["restart_generation"] = old.get("restart_generation", 0)
        elif action == "delete":
            await require_stopped(before, {key})
            del instances[key]
        else:
            instances[key] = {**old, "enabled": action != "stop"}
            if action == "restart":
                instances[key]["restart_generation"] += 1
        try:
            doc = validate_document(
                {"instances": instances, "revision": expected_revision + 1, "epoch": expected_epoch}
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        spec = doc["instances"].get(key, {})
        moved = old.get("engine_url") != spec.get("engine_url")
        if payload and moved:
            raise HTTPException(409, "Create a new engine to change the Nimbus destination.")
        if payload and old.get("kv_events_endpoint") != spec["kv_events_endpoint"]:
            await validate_upstreams(spec)
            await ask_then_confirm_administrator(
                self.request, self.store, payload.password, action="Changing a Nimbus destination"
            )
        elif payload or action in ("start", "restart"):
            _require_kv_endpoint(spec)

        async with store.transaction() as tx, tx.connection() as conn:
            bound = await self.publish(conn, settings.get(SETTING_KEY), doc)
            if moved:
                routes = await nimbus_routes.load(bound)
                try:
                    nimbus_routes.validate_transition(routes, routes, before, doc)
                except ValueError as exc:
                    raise HTTPException(409, "Remove the engine from its model first.") from exc
            await nimbus_catalog.validate_instance_change(tx, before, doc)
            await log_admin_action(
                bound,
                actor=self.actor,
                target=AuditTarget("setting", SETTING_KEY),
                action=f"nimbus.{action}",
                details={
                    "instance_id": key,
                    "revision": doc["revision"],
                    "force": force,
                    "policy": spec.get("policy"),
                    "engine_changed": moved,
                },
            )
        # The write is durable even if a worker or the manager is restarting.
        state = await manager_state(doc, force_id=key if force else None, force_pid=force_pid)
        return {
            "epoch": doc["epoch"],
            "revision": doc["revision"],
            "manager_applied": _current(doc, state),
        }


@router.put("/instances/{instance_id}")
async def edit_instance(
    instance_id: str, payload: SaveNimbusInstanceRequest, writer: _Writer = Depends()
) -> dict:
    """Edit a managed instance, keeping its engine fixed while routes refer to it."""
    return await writer.change(
        instance_id, "edit", payload.expected_epoch, payload.expected_revision, payload=payload
    )


@router.delete("/instances/{instance_id}")
async def delete_instance(
    instance_id: str, expected_epoch: str, expected_revision: int, writer: _Writer = Depends()
) -> dict:
    """Remove a stopped instance after its last binding is removed."""
    return await writer.change(instance_id, "delete", expected_epoch, expected_revision)


@router.post("/instances/{instance_id}/start")
async def start_instance(
    instance_id: str, expected_epoch: str, expected_revision: int, writer: _Writer = Depends()
) -> dict:
    """Enable the instance."""
    return await writer.change(instance_id, "start", expected_epoch, expected_revision)


@router.post("/instances/{instance_id}/stop")
async def stop_instance(
    instance_id: str,
    expected_epoch: str,
    expected_revision: int,
    force: bool = False,
    force_pid: int | None = None,
    writer: _Writer = Depends(),
) -> dict:
    """Stop admitting new work, draining existing requests unless explicitly forced."""
    return await writer.change(
        instance_id, "stop", expected_epoch, expected_revision, force=force, force_pid=force_pid
    )


@router.post("/instances/{instance_id}/restart")
async def restart_instance(
    instance_id: str,
    expected_epoch: str,
    expected_revision: int,
    force: bool = False,
    force_pid: int | None = None,
    writer: _Writer = Depends(),
) -> dict:
    """Request one restart, surviving a lost push without replaying a force command."""
    return await writer.change(
        instance_id, "restart", expected_epoch, expected_revision, force=force, force_pid=force_pid
    )


def _model_change(
    model_id: str, payload: SaveNimbusModelRequest, models: dict, before: dict
) -> tuple[dict, dict]:
    """Build both documents without letting callers allocate or reuse identities."""
    previous = {e["route_id"]: e for e in models.get(model_id, {}).get("engines", [])}
    instances = before["instances"].copy()
    engines = []
    for item in payload.engines:
        engine = item.model_dump(exclude={"spec"})
        engine["base_url"] = normalize_engine_url(item.base_url) + "/v1"
        key = item.instance_id
        if item.route_id is None:
            if key is not None:
                raise ValueError("New engines cannot reuse an existing instance ID")
            engine["route_id"] = "nimbus-" + uuid4().hex[:16]
            if item.spec is not None:
                key = engine["instance_id"] = uuid4().hex[:16]
        else:
            old = previous.pop(item.route_id, None)
            if old is None or old["instance_id"] != key:
                raise HTTPException(409, "Unknown or reassigned Nimbus route")
        if key is not None:
            if item.admission_lease_socket not in (None, lease_path(key)):
                raise ValueError("Managed Nimbus engines use an automatically assigned socket")
            engine["admission_lease_socket"] = lease_path(key)
            if item.spec is not None:
                generation = instances.get(key, {}).get("restart_generation", 0)
                instances[key] = item.spec.model_dump() | {"restart_generation": generation}
        elif item.spec is not None or not item.admission_lease_socket:
            raise ValueError("An external Nimbus engine requires only a lease socket")
        engines.append(engine)

    for removed in previous.values():
        if key := removed["instance_id"]:
            del instances[key]
    doc = validate_document({**before, "revision": before["revision"] + 1, "instances": instances})
    model = {
        "active": payload.strategy == "nimbus",
        "cloud_ttft": payload.cloud_ttft,
        "cloud_max_input_tokens": payload.cloud_max_input_tokens,
        "remote_strategy": payload.remote_strategy,
        "engines": engines,
    }
    nimbus_routes.validate_transition(models, models | {model_id: model}, before, doc)
    return model, doc


async def _check_destinations(model: dict, old: dict, doc: dict, before: dict) -> bool:
    """Check destination policy on added/changed endpoints without blocking failover on dead DNS."""
    previous = {e["route_id"]: e for e in old.get("engines", [])}
    confirm = False
    for engine in model["engines"]:
        prior = previous.get(engine["route_id"])
        if prior is None or prior["api_key_id"] != engine["api_key_id"]:
            confirm = True
        key = engine["instance_id"]
        if key is None:
            if prior is None or prior["base_url"] != engine["base_url"]:
                await _validate_base_url(engine["base_url"])
        else:
            spec = doc["instances"][key]
            prior_spec = before["instances"].get(key)
            kv_changed = prior_spec is None or spec["kv_events_endpoint"] != prior_spec.get(
                "kv_events_endpoint"
            )
            url_changed = prior_spec is None or spec["engine_url"] != prior_spec.get("engine_url")
            if prior is None or url_changed or kv_changed:
                await validate_upstreams(spec)
            elif model["active"] or spec["enabled"]:
                _require_kv_endpoint(spec)
            if kv_changed:
                confirm = True
    return confirm


@router.put("/model")
async def save_model(
    model_id: str,
    payload: SaveNimbusModelRequest,
    services: AppServices = Depends(get_services),
    writer: _Writer = Depends(),
) -> dict:
    """Commit process settings, routes, cloud strategy, revision and audit as one edit."""
    key = provider_routes._model_strategy_setting_key(model_id)
    store, settings, before = await writer.snapshot(
        payload.expected_epoch, payload.expected_revision, key
    )
    models = nimbus_routes.decode(settings.get(nimbus_routes.SETTING_KEY))
    current_strategy = _committed_strategy(services, model_id, models, settings.get(key))
    if current_strategy is not None and payload.expected_strategy != current_strategy:
        raise HTTPException(409, _CONFLICT)
    old_model = models.get(model_id, {})
    try:
        model, doc = _model_change(model_id, payload, models, before)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await require_stopped(before, before["instances"].keys() - doc["instances"].keys())
    if await _check_destinations(model, old_model, doc, before):
        await ask_then_confirm_administrator(
            writer.request, writer.store, payload.password, action="Changing a Nimbus destination"
        )
    await _sync_worker_for_validation(
        services,
        writer.store,
        model_id,
        current_strategy,
        payload.strategy,
        payload.remote_strategy,
    )

    async with model_router_transition_lock(services, model_id):
        if (
            current_strategy is not None
            and getattr(services, "router", None) is not None
            and provider_routes._strategy_for_model(services, model_id) != current_strategy
        ):
            raise HTTPException(409, _CONFLICT)
        await provider_routes.validate_nimbus_model(
            services,
            writer.store,
            model_id,
            model,
            payload.strategy,
            previous_engines=old_model.get("engines", ()),
        )
        async with store.transaction() as tx, tx.connection() as conn:
            bound = await writer.publish(conn, settings.get(SETTING_KEY), doc)
            if await tx.fetch_setting(nimbus_routes.SETTING_KEY) != settings.get(
                nimbus_routes.SETTING_KEY
            ) or await tx.fetch_setting(key) != settings.get(key):
                raise HTTPException(409, _CONFLICT)
            updated = models | {model_id: model}
            # Check the committed model still exists *before* writing its strategy.
            await nimbus_catalog.validate_runtime_write(tx, updated, doc)
            if not model["active"] and not model["engines"]:
                del updated[model_id]
            await bound.set_setting(
                nimbus_routes.SETTING_KEY,
                json.dumps(updated, allow_nan=False),
                "json",
                writer.admin_id,
            )
            # An older worker must restore only the cloud leg. The local destinations
            # never enter provider_route_candidates, even in the inactive state.
            strategy = payload.remote_strategy if model["active"] else payload.strategy
            if settings.get(key) != strategy:
                await bound.set_setting(key, strategy, "string", writer.admin_id)
            await nimbus_routes.bump(conn, {model_id})
            await log_admin_action(
                bound,
                actor=writer.actor,
                target=AuditTarget.model(model_id),
                action="nimbus.model.update",
                details={
                    "revision": doc["revision"],
                    "strategy": payload.strategy,
                    "remote_strategy": payload.remote_strategy,
                    "route_ids": [e["route_id"] for e in model["engines"]],
                },
            )
    state = await manager_state(doc)
    await provider_routes.refresh_nimbus_model(services, writer.store, model_id)
    return {
        "epoch": doc["epoch"],
        "revision": doc["revision"],
        "manager_applied": _current(doc, state),
    }
