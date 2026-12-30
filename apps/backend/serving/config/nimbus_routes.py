"""Local Nimbus routes kept out of candidate tables understood by older workers.

A pre-Nimbus worker must see an ordinary cloud-only model. In particular, an
unknown capabilities field on a candidate would not prevent direct dispatch.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from llm_nimbus.manager.contract import lease_path, managed_id, normalize_engine_url
from pydantic import BaseModel, ConfigDict, Field
from yarl import URL

from serving.adapters.base import validate_admission_lease_socket

SETTING_KEY = "nimbus_model_routes"


class NimbusRouteConflict(ValueError):
    """A concurrent route write would bypass Nimbus or remove a bound model."""


class _Engine(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    route_id: str = Field(pattern=r"^nimbus-[0-9a-f]{16}$")
    instance_id: str | None
    base_url: str
    admission_lease_socket: str
    provider_model_id: str = Field(min_length=1, max_length=512)
    api_key_id: str | None = Field(min_length=1, max_length=128)
    weight: float = Field(ge=0, allow_inf_nan=False)
    disabled: bool


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    active: bool
    cloud_ttft: dict[str, Any] | None
    cloud_max_input_tokens: int | None = Field(ge=1)
    remote_strategy: Literal["fixed", "routewise"]
    engines: list[_Engine] = Field(max_length=1)


def address(base_url: str) -> tuple[str, int | None]:
    """Identify a single engine across URL paths, case and explicit default ports."""
    try:
        url = URL(base_url)
        return ((url.host or "").rstrip(".").lower(), url.port)
    except ValueError:
        raise ValueError("Invalid Nimbus engine address") from None


def engine_addresses(models: dict) -> set[tuple[str, int | None]]:
    """Include disabled routes and warm engines currently outside the active strategy."""
    return {address(engine["base_url"]) for model in models.values() for engine in model["engines"]}


def _socket_identity(engine: _Engine) -> str:
    socket = engine.admission_lease_socket
    validate_admission_lease_socket(socket, "nimbus")
    if engine.instance_id is not None:
        if socket != lease_path(engine.instance_id):
            raise ValueError("Use the canonical managed Nimbus lease socket path")
        return socket
    try:
        resolved = str(Path(socket).resolve())
        if managed_id(socket) or managed_id(resolved):
            raise ValueError("External routes cannot use managed Nimbus lease sockets")
        return resolved
    except (OSError, RuntimeError):
        raise ValueError("Cannot resolve the external Nimbus lease socket") from None


def pinned_keys(models: dict) -> set[str]:
    """Reserve database keys even while their local engines are inactive."""
    return {
        key
        for model in models.values()
        for engine in model["engines"]
        if (key := engine.get("api_key_id")) and not key.startswith("env:")
    }


def _validate_routes(models: dict) -> None:
    from routing.strategies.nimbus import NimbusParams

    routes, sockets, addresses = set(), set(), set()
    for model_id, data in models.items():
        if (
            not isinstance(model_id, str)
            or not model_id
            or model_id.strip() != model_id
            or model_id == "@providers"
            or any(ord(c) < 32 for c in model_id)
        ):
            raise ValueError("Invalid Nimbus model ID")
        model = _Model.model_validate(data)
        if model.active or model.cloud_ttft is not None:
            NimbusParams.model_validate(
                {
                    "cloud_ttft": model.cloud_ttft,
                    "cloud_max_input_tokens": model.cloud_max_input_tokens,
                },
                strict=True,
            )
        for engine in model.engines:
            if not engine.provider_model_id.strip() or (
                engine.api_key_id is not None and not engine.api_key_id.strip()
            ):
                raise ValueError("Empty Nimbus provider model or API key ID")
            origin = normalize_engine_url(engine.base_url)
            if engine.base_url != origin + "/v1":
                raise ValueError("Nimbus base_url must be the canonical engine URL plus /v1")
            path = _socket_identity(engine)
            endpoint = address(origin)
            if engine.route_id in routes or path in sockets or endpoint in addresses:
                raise ValueError("Duplicate Nimbus route ID, lease socket or engine host and port")
            routes.add(engine.route_id)
            sockets.add(path)
            addresses.add(endpoint)


def decode(raw: str | None) -> dict:
    """Only an absent setting means there are no runtime Nimbus routes."""
    if raw is None:
        return {}
    models = json.loads(raw)
    if not isinstance(models, dict):
        raise ValueError("Expected a Nimbus model map")
    _validate_routes(models)
    return models


async def load(op_store: Any) -> dict:
    """Read a committed or transaction-bound snapshot using the caller's store."""
    row = await op_store.get_setting(SETTING_KEY)
    return decode(row["value"] if row is not None else None)


def validate_bindings(models: dict, document: dict) -> None:
    """Check that each managed lease is paired with its own SGLang process."""
    _validate_routes(models)
    instances = document["instances"]
    owners = {address(spec["engine_url"]): key for key, spec in instances.items()}
    if len(owners) != len(instances):
        raise ValueError("Duplicate Nimbus engine host and port")
    for model in models.values():
        for engine in model["engines"]:
            key = engine["instance_id"]
            if key is None:
                if address(engine["base_url"]) in owners:
                    raise ValueError("External route targets a managed Nimbus engine")
            elif key not in instances or instances[key]["engine_url"] + "/v1" != engine["base_url"]:
                raise ValueError("Missing or mismatched managed Nimbus instance")


def validate_transition(
    before_models: dict, after_models: dict, before_document: dict, after_document: dict
) -> None:
    """Prevent backup and admin writes from repurposing a live lease identity."""
    validate_bindings(after_models, after_document)
    before, after = before_document["instances"], after_document["instances"]
    for key in before.keys() & after.keys():
        if before[key]["engine_url"] != after[key]["engine_url"]:
            raise ValueError("Cannot change the engine URL of a managed Nimbus instance")
    routes = {
        engine["route_id"]: (model_id, engine)
        for model_id, model in after_models.items()
        for engine in model["engines"]
    }
    for model_id, model in before_models.items():
        for engine in model["engines"]:
            route = routes.get(engine["route_id"])
            if route is None:
                if engine["instance_id"] in after:
                    raise ValueError("Remove the stopped Nimbus instance with its route")
                continue
            owner, updated = route
            if owner != model_id or any(
                updated[field] != engine[field]
                for field in ("instance_id", "base_url", "admission_lease_socket")
            ):
                raise ValueError("Cannot reassign a Nimbus route to another model or engine")


async def bump(conn: Any, model_ids: set[str]) -> None:
    """Publish changes atomically. The 0013 trigger ignores this site setting."""
    if not model_ids:
        return
    await conn.execute(
        """
        WITH changed AS (
            INSERT INTO config_source_revisions AS r (source, epoch, revision, contracts)
            VALUES ('routing', substr(md5(random()::text || clock_timestamp()::text),1,16),
                    1, '{}'::jsonb)
            ON CONFLICT(source) DO UPDATE SET revision=r.revision+1, updated_at=NOW()
            RETURNING revision
        )
        INSERT INTO routing_config_revisions(model_id, revision)
        SELECT unnest($1::text[]), revision FROM changed
        ON CONFLICT(model_id) DO UPDATE SET revision=EXCLUDED.revision
        """,
        sorted(model_ids),
    )


async def refuse_pinned_key(op_store: Any, key_id: str) -> None:
    """Raise ``NimbusRouteConflict`` while a Nimbus engine is bound to this database key."""
    if key_id in pinned_keys(await load(op_store)):
        raise NimbusRouteConflict("Unbind the API key from its Nimbus engine first")
