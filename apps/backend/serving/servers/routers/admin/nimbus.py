"""Configure SGLang admission processes without tying them to gateway workers."""

import json
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from llm_nimbus.manager.contract import (
    lease_path,
    managed_id,
    normalize_engine_url,
    runtime_dir,
    validate_update,
)

from serving.audit import AuditActor, AuditTarget
from serving.config import app_config, nimbus_catalog, nimbus_routes
from serving.config.nimbus_instances import (
    SETTING_KEY,
    decode_document,
    is_manager_state_current,
    manager_state,
    require_stopped as _require_instances_stopped,
)
from serving.routing_runtime.errors import RoutingRuntimeError
from serving.schemas_admin import (
    NimbusDecisionBucket,
    NimbusDecisionsResponse,
    SaveNimbusInstanceRequest,
    SaveNimbusModelRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    AppServices,
    get_admin_audit_actor,
    get_db_pool,
    get_operational_store,
    get_services,
    model_router_transition_lock,
    verify_admin_access,
)
from serving.servers.routers.admin import provider_routes
from serving.servers.routers.admin._common import DECISIONS_RANGE_SECONDS, require_db_pool
from serving.servers.routers.admin.provider_routes import _validate_base_url
from serving.servers.routers.admin.reauthentication import ask_then_confirm_administrator
from serving.servers.routers.admin.strategy_snapshot import StrategySnapshot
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
    return is_manager_state_current(doc, state)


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


@router.get("/decisions")
async def get_nimbus_decisions(
    model_id: str = Query(min_length=1),
    range: Literal["24h", "7d", "30d"] = "24h",
    _admin: str = Depends(verify_admin_access),
    pool=Depends(get_db_pool),
) -> NimbusDecisionsResponse:
    """Count successful requests once, by the pool Nimbus actually used.

    Use the destination recorded at dispatch. Neither today's route membership
    nor an offload attempt tells us which pool served a historical request.
    Alias requests also carry the canonical model that owned the decision.
    """
    pool = require_db_pool(pool)
    window_seconds, bucket_seconds = DECISIONS_RANGE_SECONDS[range]
    rows = await pool.fetch(
        """
        SELECT to_timestamp(floor(extract(epoch FROM timestamp) / $3::int) * $3::int)
                   AS bucket_start,
               COUNT(*) FILTER (WHERE metadata->'nimbus'->>'destination' = 'local') AS local,
               COUNT(*) FILTER (WHERE metadata->'nimbus'->>'destination' = 'remote') AS remote
        FROM api_logs
        WHERE metadata ? 'nimbus'
          AND COALESCE(metadata->'nimbus'->>'model_id', model_id) = $1
          AND timestamp >= NOW() - ($2::int * interval '1 second')
          AND timestamp <= NOW()
          AND status_code BETWEEN 200 AND 299
          AND error IS NULL
          AND (metadata->>'synthetic_probe') IS DISTINCT FROM 'true'
          AND (metadata->>'empty_completion') IS DISTINCT FROM 'true'
          AND metadata->'nimbus'->>'destination' IN ('local', 'remote')
        GROUP BY 1
        ORDER BY 1
        """,
        model_id,
        window_seconds,
        bucket_seconds,
    )
    buckets = [NimbusDecisionBucket(**row) for row in rows]
    return NimbusDecisionsResponse(
        model_id=model_id,
        range=range,
        bucket_seconds=bucket_seconds,
        local=sum(bucket.local for bucket in buckets),
        remote=sum(bucket.remote for bucket in buckets),
        buckets=buckets,
    )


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
        strategy = provider_routes.committed_model_strategy(
            services, model_id, entries, stored_strategy
        )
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
    try:
        await _require_instances_stopped(document, removed, state_reader=manager_state)
    except RoutingRuntimeError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc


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

    def config_store(self):
        """Require one transactional configuration store for every Nimbus write."""
        store = app_config.attached_store()
        if self.store is None or store is None:
            raise HTTPException(503, "Nimbus configuration needs a database.")
        return store

    @staticmethod
    def check_version(settings: dict, expected_epoch: str, expected_revision: int) -> dict:
        """Check the shared version used by model edits and process controls."""
        before = decode_document(settings.get(SETTING_KEY))
        if (expected_epoch, expected_revision) != (before["epoch"], before["revision"]):
            raise HTTPException(409, _CONFLICT)
        return before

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
        store = self.config_store()
        settings = await _settings(store, self.store, None)
        before = self.check_version(settings, expected_epoch, expected_revision)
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
            doc = validate_update(
                {
                    "instances": instances,
                    "revision": expected_revision + 1,
                    "epoch": expected_epoch,
                },
                previous=before,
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
            try:
                await nimbus_catalog.validate_instance_change(tx, before, doc)
            except RoutingRuntimeError as exc:
                raise HTTPException(exc.status_code, exc.detail) from exc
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
                    "kv_events_endpoint": spec.get("kv_events_endpoint"),
                    "target_changed": action == "edit"
                    and old.get("kv_events_endpoint") != spec.get("kv_events_endpoint"),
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
    doc = validate_update(
        {**before, "revision": before["revision"] + 1, "instances": instances}, previous=before
    )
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
    store = writer.config_store()
    snapshot = await StrategySnapshot.read(store, writer.store, model_id)
    settings = snapshot.settings
    before = writer.check_version(settings, payload.expected_epoch, payload.expected_revision)
    models = nimbus_routes.decode(settings.get(nimbus_routes.SETTING_KEY))
    stored_strategy = settings.get(key)
    current_strategy = provider_routes.committed_model_strategy(
        services, model_id, models, stored_strategy
    )
    if current_strategy is not None and payload.expected_strategy != current_strategy:
        raise HTTPException(409, _CONFLICT)
    old_model = models.get(model_id, {})
    try:
        model, doc = _model_change(model_id, payload, models, before)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    await require_stopped(before, before["instances"].keys() - doc["instances"].keys())
    target_changed = await _check_destinations(model, old_model, doc, before)
    if target_changed:
        await ask_then_confirm_administrator(
            writer.request, writer.store, payload.password, action="Changing a Nimbus destination"
        )
    async with model_router_transition_lock(services, model_id):
        await provider_routes.validate_nimbus_model(
            services,
            writer.store,
            model_id,
            model,
            payload.strategy,
            previous_engines=old_model.get("engines", ()),
            snapshot=snapshot,
        )
        async with store.transaction() as tx, tx.connection() as conn:
            await snapshot.lock_for_write(conn)
            bound = await writer.publish(conn, settings.get(SETTING_KEY), doc)
            if await tx.fetch_setting(nimbus_routes.SETTING_KEY) != settings.get(
                nimbus_routes.SETTING_KEY
            ) or await tx.fetch_setting(key) != settings.get(key):
                raise HTTPException(409, _CONFLICT)
            updated = models | {model_id: model}
            # Check the committed model still exists *before* writing its strategy.
            try:
                await nimbus_catalog.validate_runtime_write(tx, updated, doc)
            except RoutingRuntimeError as exc:
                raise HTTPException(exc.status_code, exc.detail) from exc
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
                    "target_changed": target_changed,
                    "engines": [
                        {k: e[k] for k in ("route_id", "instance_id", "base_url", "api_key_id")}
                        | {
                            "kv_events_endpoint": doc["instances"]
                            .get(e["instance_id"], {})
                            .get("kv_events_endpoint")
                        }
                        for e in model["engines"]
                    ],
                },
            )
    state = await manager_state(doc)
    await provider_routes.refresh_nimbus_model(services, writer.store, model_id)
    return {
        "epoch": doc["epoch"],
        "revision": doc["revision"],
        "manager_applied": _current(doc, state),
    }
