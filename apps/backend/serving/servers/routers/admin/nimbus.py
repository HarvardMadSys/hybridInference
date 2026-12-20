"""Configure SGLang admission processes without tying them to gateway workers."""

import json

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.audit import AuditActor, AuditTarget
from serving.config import app_config, nimbus_catalog
from serving.config.nimbus_instances import (
    SETTING_KEY,
    decode_document,
    load_document,
    manager_state,
)
from serving.nimbus_manager.contract import lease_path, managed_id, runtime_dir, validate_document
from serving.schemas_admin import CreateNimbusInstanceRequest, SaveNimbusInstanceRequest
from serving.servers.auth import log_admin_action
from serving.servers.deps import get_admin_audit_actor, get_operational_store, verify_admin_access
from serving.servers.routers.admin.provider_routes import _validate_base_url
from serving.servers.routers.admin.reauthentication import ask_then_confirm_administrator
from serving.utils.admin_upstreams import private_upstreams_allowed

router = APIRouter(prefix="/admin/nimbus/instances", tags=["admin"])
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


@router.get("")
async def list_instances(
    _admin: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> dict:
    """List configured instances, process status for the same version, and external sockets."""
    doc = await load_document(op_store) if op_store is not None else decode_document(None)
    models = nimbus_catalog.socket_models()
    state = await manager_state()
    current = _current(doc, state)
    statuses = state["instances"] if current else {}
    return {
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
        store = app_config.attached_store()
        if self.store is None or store is None:
            raise HTTPException(503, "Nimbus configuration needs a database.")
        row = await self.store.get_setting(SETTING_KEY)
        raw = row["value"] if row else None
        before = decode_document(raw)
        if (expected_epoch, expected_revision) != (before["epoch"], before["revision"]):
            raise HTTPException(409, _CONFLICT)
        instances = before["instances"].copy()
        if action == "create":
            if key in instances:
                raise HTTPException(409, "Nimbus instance already exists.")
        elif key not in instances:
            raise HTTPException(404, "Unknown managed Nimbus instance.")
        old = instances.get(key, {})
        if force and (force_pid is None or force_pid <= 0):
            raise HTTPException(422, "Force Stop and Force Restart require the current process ID.")
        if payload:
            instances[key] = payload.model_dump(
                exclude={"expected_epoch", "expected_revision", "instance_id"}
            )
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
        if payload and (moved or old.get("kv_events_endpoint") != spec["kv_events_endpoint"]):
            await validate_upstreams(spec)
            await ask_then_confirm_administrator(
                self.request, self.store, payload.password, action="Changing a Nimbus destination"
            )
        elif payload or action in ("start", "restart"):
            _require_kv_endpoint(spec)

        async with store.transaction() as tx, tx.connection() as conn:
            bound = self.store.on_connection(conn)
            if not await bound.compare_and_set_setting(
                SETTING_KEY, raw, json.dumps(doc, allow_nan=False), "json", self.admin_id
            ):
                raise HTTPException(409, _CONFLICT)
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


@router.post("")
async def create_instance(
    payload: CreateNimbusInstanceRequest, writer: _Writer = Depends()
) -> dict:
    """Create a managed instance without changing any external sockets."""
    return await writer.change(
        payload.instance_id,
        "create",
        payload.expected_epoch,
        payload.expected_revision,
        payload=payload,
    )


@router.put("/{instance_id}")
async def edit_instance(
    instance_id: str, payload: SaveNimbusInstanceRequest, writer: _Writer = Depends()
) -> dict:
    """Edit a managed instance, keeping its engine fixed while routes refer to it."""
    return await writer.change(
        instance_id, "edit", payload.expected_epoch, payload.expected_revision, payload=payload
    )


@router.delete("/{instance_id}")
async def delete_instance(
    instance_id: str, expected_epoch: str, expected_revision: int, writer: _Writer = Depends()
) -> dict:
    """Remove a stopped instance after its last binding is removed."""
    return await writer.change(instance_id, "delete", expected_epoch, expected_revision)


@router.post("/{instance_id}/start")
async def start_instance(
    instance_id: str, expected_epoch: str, expected_revision: int, writer: _Writer = Depends()
) -> dict:
    """Enable the instance."""
    return await writer.change(instance_id, "start", expected_epoch, expected_revision)


@router.post("/{instance_id}/stop")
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


@router.post("/{instance_id}/restart")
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
