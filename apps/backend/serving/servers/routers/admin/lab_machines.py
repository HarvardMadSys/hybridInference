"""Admin control of the lab machines batch work may use: Admin -> Batches -> Lab machines.

A lab route runs on a machine lent to batch work and serves batch work only
(``serving.config.lab_machines``, ``serving.config.batch_routes``). Its
machine's proxy runs the engines as preemptible: they give their GPUs back to
the machine's own users and to interactive models on demand, and a request cut
off that way is answered ``model_queued``, so its batch item waits unspent.

These endpoints read and set the switches that let lab routes take batch work:
one for every machine (``PATCH``) and one per machine (``PUT`` / ``DELETE``).
The view (``GET``) lists every machine a route names or the switches hold, with
its lab routes, the batch requests of their models and the live status of its
proxy, read from the machine's ``status_url``.

After a write that turns a machine's batch work on or off, its proxy is told at
``<origin of status_url>/admin/preemptible``, so it stops (or resumes) its
preemptible engines at once. A proxy that cannot be told does not undo the
switch: routing has already stopped sending it batch work, and its idle timeout
frees the GPUs later. Each proxy's answer is returned as ``proxy_sync``.

Both proxy calls carry ``LOCAL_API_KEY`` as a bearer key, so they go only where
the gateway already sends that key (:func:`_key_origins`): the scheme, host and
port the catalog gives one of the machine's lab routes, which only a confirmed
catalog change moves, or those of one of its lab routes that sends
``LOCAL_API_KEY`` itself, whose keys move somewhere new only with a
confirmation too. Not wherever a lab route points now: the Routing tab
retargets one onto another provider, a custom one included, without a
confirmation where that provider's own keys already go, and the route keeps its
machine. The status address an administrator stores is not trusted with the key
on its own either: an address elsewhere is not called at all, and the page says
why. The calls follow no redirect, refuse cloud metadata addresses (and private
ones under ``ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0``), give up after
``_PROXY_TIMEOUT_SECONDS`` and read at most ``_MAX_STATUS_BYTES``. A failure is
reported in the response, never raised, so the page can say what went wrong.
"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import ValidationError

from routing.endpoints import lab_machine_for_adapter, route_id_for_adapter
from serving.audit import AuditActor, AuditTarget
from serving.config.app_config import config_value
from serving.config.batch_routes import lab_routes_served, route_batch_allowed
from serving.config.lab_machines import (
    LAB_MACHINE_ID_PATTERN,
    LAB_MACHINES_SETTING_KEY,
    LAB_MACHINES_VALUE_TYPE,
    LabMachine,
    LabMachineResolver,
    LabMachinesDocument,
    decode_document,
    encode_document,
)
from serving.http import read_at_most
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.schemas_admin import (
    LabMachineBatchItem,
    LabMachineItem,
    LabMachineRouteItem,
    LabMachinesResponse,
    LabMachineSyncResult,
    LabProxyStatus,
    PutLabMachineRequest,
    UpdateLabMachinesRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_batch_store,
    get_operational_store,
    get_services,
    verify_admin_access,
)
from serving.servers.routers.admin.provider_routes import BASELINE_ENTRIES_ATTR, _route_secrets
from serving.utils.admin_upstreams import admin_upstream_socket
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

#: The key the gateway shares with its local inference proxies, which a lab
#: machine's proxy checks on its control endpoints.
PROXY_API_KEY_KEY = "LOCAL_API_KEY"
#: Where, at the status address's origin, a proxy takes its preemptible switch.
PREEMPTIBLE_PATH = "/admin/preemptible"

#: How long a proxy call may take. A proxy answers both from memory.
_PROXY_TIMEOUT_SECONDS = 10.0
#: Largest status read: a proxy with a few GPUs and engines answers in kilobytes.
_MAX_STATUS_BYTES = 2 * 1024 * 1024
#: Largest answer read from the preemptible switch, which is only acknowledged.
_MAX_SYNC_BYTES = 64 * 1024
_DEFAULT_PORTS = {"http": 80, "https": 443}
_SCHEMES = frozenset(_DEFAULT_PORTS)

#: Scheme, host and port of an address, the scheme's default port filled in.
_Origin = tuple[str, str, int]

_MACHINE_ID = Path(
    ...,
    pattern=LAB_MACHINE_ID_PATTERN,
    description="Lowercase letters, digits and dashes, starting with a letter or digit.",
)


class ProxyUnavailable(Exception):
    """A lab machine's proxy could not be read or told; the message says why, for the page."""


def _api_key() -> str:
    return (config_value(PROXY_API_KEY_KEY) or "").strip()


async def _proxy_call(
    method: str,
    url: str,
    api_key: str,
    *,
    body: dict[str, Any] | None = None,
    max_bytes: int,
) -> tuple[int, bytes]:
    """Make one bounded request to a lab machine's proxy and return its status and body.

    Raises:
        ProxyUnavailable: The address is not http(s), or the proxy could not
            be reached in time.
    """
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        scheme = ""
    if scheme not in _SCHEMES:
        raise ProxyUnavailable("The proxy's address is not an http or https address.")
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=_PROXY_TIMEOUT_SECONDS),
                connector=aiohttp.TCPConnector(socket_factory=admin_upstream_socket),
            ) as session,
            # A redirect would carry the key to wherever it points.
            session.request(
                method, url, headers=headers, json=body, allow_redirects=False
            ) as response,
        ):
            payload = await read_at_most(response, max_bytes)
            return response.status, payload
    except TimeoutError:
        raise ProxyUnavailable(
            f"The proxy did not answer within {_PROXY_TIMEOUT_SECONDS:.0f} s."
        ) from None
    except aiohttp.ClientError as exc:
        raise ProxyUnavailable(f"The proxy could not be reached: {exc}") from None


def _refused(status: int) -> ProxyUnavailable:
    if status in (401, 403):
        return ProxyUnavailable(
            f"The proxy refused the key (HTTP {status}). Check {PROXY_API_KEY_KEY}."
        )
    return ProxyUnavailable(f"The proxy answered HTTP {status}.")


async def fetch_proxy_status(url: str, api_key: str) -> LabProxyStatus:
    """GET a lab machine proxy's status at *url* and read the fields this gateway shows.

    Raises:
        ProxyUnavailable: The proxy could not be reached, refused the key,
            answered another status, more than ``_MAX_STATUS_BYTES``, or
            something other than a status object.
    """
    status, body = await _proxy_call("GET", url, api_key, max_bytes=_MAX_STATUS_BYTES)
    if status != 200:
        raise _refused(status)
    if len(body) > _MAX_STATUS_BYTES:
        raise ProxyUnavailable(f"The proxy answered more than {_MAX_STATUS_BYTES // 1024} KiB.")
    try:
        payload = json.loads(body)
    except ValueError:
        raise ProxyUnavailable("The proxy answered something other than JSON.") from None
    if not isinstance(payload, dict):
        raise ProxyUnavailable("The proxy answered something other than a status object.")
    try:
        return LabProxyStatus.model_validate(payload)
    except ValidationError as exc:
        logger.warning("lab machines: the status at %s does not parse: %s", url, exc)
        raise ProxyUnavailable("The proxy answered a status this gateway cannot read.") from None


def preemptible_url(status_url: str) -> str:
    """The address of the preemptible switch of the proxy *status_url* belongs to."""
    parts = urlsplit(status_url)
    return f"{parts.scheme.lower()}://{parts.netloc}{PREEMPTIBLE_PATH}"


async def tell_proxy(status_url: str, enabled: bool, api_key: str) -> None:
    """POST ``{"enabled": enabled}`` to the proxy's preemptible switch.

    Raises:
        ProxyUnavailable: The proxy could not be reached or did not take it.
    """
    status, _body = await _proxy_call(
        "POST",
        preemptible_url(status_url),
        api_key,
        body={"enabled": enabled},
        max_bytes=_MAX_SYNC_BYTES,
    )
    if not 200 <= status < 300:
        raise _refused(status)


@dataclass(frozen=True, slots=True)
class _LabRoute:
    """One lab route in the route table, with every route key its model is named by."""

    model_id: str
    adapter: Any
    route_keys: frozenset[str]


def _lab_routes(services: Any) -> dict[str, list[_LabRoute]]:
    """Map each machine id a published route names to its lab routes, in route order."""
    router = getattr(services, "router", None)
    active_table = resolve_active_live_routing_table(services, router)
    if active_table is not None:
        found: dict[str, list[_LabRoute]] = defaultdict(list)
        for bundle in active_table.all_bundles().values():
            if (
                bundle.model_type == "embedding"
                or active_table.is_model_retired(bundle.model_id)
                or not getattr(bundle.route, "published", True)
            ):
                continue
            route_keys = frozenset({bundle.model_id, *bundle.aliases})
            for entry in getattr(bundle.route, "adapters", None) or ():
                adapter = entry[0]
                machine_id = lab_machine_for_adapter(adapter)
                if machine_id is not None:
                    found[machine_id].append(
                        _LabRoute(
                            model_id=bundle.model_id,
                            adapter=adapter,
                            route_keys=route_keys,
                        )
                    )
        return dict(found)
    routes = getattr(router, "routes", None)
    if not isinstance(routes, dict):
        return {}
    items = list(routes.items())
    keys: dict[str, set[str]] = defaultdict(set)
    for route_key, route in items:
        keys[getattr(route, "canonical_model_id", None) or route_key].add(route_key)
    found = defaultdict(list)
    seen: set[str] = set()
    for route_key, route in items:
        canonical = getattr(route, "canonical_model_id", None) or route_key
        if canonical in seen or not getattr(route, "published", True):
            continue
        seen.add(canonical)
        for entry in getattr(route, "adapters", None) or ():
            adapter = entry[0]
            machine_id = lab_machine_for_adapter(adapter)
            if machine_id is not None:
                found[machine_id].append(
                    _LabRoute(
                        model_id=canonical, adapter=adapter, route_keys=frozenset(keys[canonical])
                    )
                )
    return dict(found)


def _origin(url: str | None) -> _Origin | None:
    """Scheme, host and port of an http(s) *url*; None for anything else."""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    return scheme, parts.hostname.rstrip(".").lower(), port or _DEFAULT_PORTS[scheme]


def _origin_text(origin: _Origin) -> str:
    scheme, host, port = origin
    return f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def _catalog_adapters(route: Any) -> list[Any]:
    """The adapters the catalog gave *route*, whatever the Routing tab has made of them since.

    The Routing tab saves a catalog model's routes (``BASELINE_ENTRIES_ATTR``)
    before it first changes the model, and no later edit, restore, reconcile or
    saved edit reapplied at start changes that copy; until the first change the
    live routes are the catalog's. A model created on the Routing tab has none.
    """
    catalog = getattr(route, BASELINE_ENTRIES_ATTR, None)
    entries = getattr(route, "adapters", None) if catalog is None else catalog
    return [entry[0] for entry in entries or ()]


def _key_origins(
    services: Any, lab_routes: dict[str, list[_LabRoute]], api_key: str
) -> dict[str, frozenset[_Origin]]:
    """Where each machine's proxy may be sent ``LOCAL_API_KEY`` (*api_key*), by machine id.

    Only where the key already goes: the scheme, host and port the catalog
    gives one of the machine's lab routes, which only a confirmed catalog
    change moves, and those of its live lab routes (*lab_routes*) that send the
    key themselves, since moving a route's keys somewhere new needs an
    administrator's confirmation (``provider_routes._verify_for_save``). Not
    those of every live lab route: one retargeted onto another provider keeps
    its machine but sends that provider's keys, and the move needs no
    confirmation where those keys already go, such as a custom provider's own
    base URL.
    """
    found: dict[str, set[_Origin]] = defaultdict(set)
    router = getattr(services, "router", None)
    active_table = resolve_active_live_routing_table(services, router)
    if active_table is not None:
        reconciler = getattr(services, "routing_reconciler", None)
        catalog_seeds = getattr(reconciler, "catalog_seeds", None) or {}
        for seed in catalog_seeds.values():
            if seed.model_type == "embedding" or active_table.is_model_retired(seed.model_id):
                continue
            for r_seed in seed.routes:
                machine_id = lab_machine_for_adapter(r_seed.adapter)
                origin = _origin(getattr(r_seed.adapter.config, "base_url", None))
                if machine_id is not None and origin is not None:
                    found[machine_id].add(origin)
        for bundle in active_table.all_bundles().values():
            if (
                bundle.model_type == "embedding"
                or bundle.origin == "runtime"
                or bundle.model_id in catalog_seeds
                or active_table.is_model_retired(bundle.model_id)
            ):
                continue
            for adapter in _catalog_adapters(bundle.route):
                machine_id = lab_machine_for_adapter(adapter)
                origin = _origin(getattr(adapter.config, "base_url", None))
                if machine_id is not None and origin is not None:
                    found[machine_id].add(origin)
    else:
        routes = getattr(router, "routes", None)
        if isinstance(routes, dict):
            # Aliases share their model's route: each route once.
            for route in {id(route): route for route in list(routes.values())}.values():
                for adapter in _catalog_adapters(route):
                    machine_id = lab_machine_for_adapter(adapter)
                    origin = _origin(getattr(adapter.config, "base_url", None))
                    if machine_id is not None and origin is not None:
                        found[machine_id].add(origin)
    for machine_id, machine_routes in lab_routes.items():
        for lab_route in machine_routes:
            origin = _origin(getattr(lab_route.adapter.config, "base_url", None))
            if origin is not None and api_key and api_key in _route_secrets(lab_route.adapter):
                found[machine_id].add(origin)
    return {machine_id: frozenset(origins) for machine_id, origins in found.items()}


def _key_refusal(url: str, origins: frozenset[_Origin]) -> str | None:
    """Why *url* is not sent ``LOCAL_API_KEY``, or None when it is at one of *origins*.

    A status address is stored by any administrator credential, the admin
    token included, without a confirmation. Sent the key wherever it points,
    it would hand the key to any server it named.
    """
    if _origin(url) in origins:
        return None
    if not origins:
        return (
            f"The gateway sends {PROXY_API_KEY_KEY} only to the scheme, host and port of one of "
            "a machine's lab routes, and no route names this machine."
        )
    return (
        f"The gateway sends {PROXY_API_KEY_KEY} only to the scheme, host and port of one of "
        f"this machine's lab routes as the catalog sets them, or of one that sends "
        f"{PROXY_API_KEY_KEY} itself ({', '.join(sorted(map(_origin_text, origins)))}), and "
        "this status address is elsewhere."
    )


def _route_item(services: Any, lab_route: _LabRoute) -> LabMachineRouteItem:
    router = getattr(services, "router", None)
    resolver = getattr(router, "batch_route_resolver", None)
    route_id = route_id_for_adapter(lab_route.adapter)
    served = lab_routes_served(
        router,
        getattr(services, "model_router_registry", None),
        lab_route.model_id,
        app_services=services,
    )
    return LabMachineRouteItem(
        model_id=lab_route.model_id,
        route_id=route_id,
        base_url=getattr(lab_route.adapter.config, "base_url", None),
        batch_allowed=route_batch_allowed(
            resolver, lab_route.model_id, lab_route.adapter, lab_routes=served
        ),
        batch_choice=resolver.choice(lab_route.model_id, route_id)
        if resolver is not None
        else None,
    )


def _batch_items(
    lab_routes: list[_LabRoute], stats: dict[str, dict[str, int]] | None
) -> list[LabMachineBatchItem]:
    keys: dict[str, set[str]] = defaultdict(set)
    for lab_route in lab_routes:
        keys[lab_route.model_id].update(lab_route.route_keys)
    items: list[LabMachineBatchItem] = []
    for model_id in sorted(keys):
        if stats is None:
            items.append(LabMachineBatchItem(model_id=model_id))
            continue
        items.append(
            LabMachineBatchItem(
                model_id=model_id,
                queued=sum(int(stats.get(key, {}).get("queued", 0)) for key in keys[model_id]),
                running=sum(int(stats.get(key, {}).get("running", 0)) for key in keys[model_id]),
            )
        )
    return items


async def _status(
    url: str | None, api_key: str, origins: frozenset[_Origin]
) -> tuple[LabProxyStatus | None, str | None]:
    if not url:
        return None, None
    if (refusal := _key_refusal(url, origins)) is not None:
        return None, refusal
    try:
        return await fetch_proxy_status(url, api_key), None
    except ProxyUnavailable as exc:
        return None, str(exc)
    except Exception:  # a page that shows what it can beats one that fails
        logger.warning("lab machines: reading the status at %s failed", url, exc_info=True)
        return None, "The proxy's status could not be read."


async def _view(
    services: Any,
    batch_store: Any,
    document: LabMachinesDocument,
    *,
    ready: bool,
    proxy_sync: list[LabMachineSyncResult] | None = None,
) -> LabMachinesResponse:
    lab_routes = _lab_routes(services)
    stats: dict[str, dict[str, int]] | None = None
    if batch_store is not None and lab_routes:
        try:
            stats = await batch_store.model_stats()
        except Exception as exc:  # the machines are still worth showing without counts
            logger.warning("lab machines: could not count batch requests per model: %s", exc)
    machine_ids = sorted(set(lab_routes) | set(document.machines))
    api_key = _api_key()
    key_origins = _key_origins(services, lab_routes, api_key)
    statuses = await asyncio.gather(
        *(
            _status(
                _status_url(document, machine_id),
                api_key,
                key_origins.get(machine_id, frozenset()),
            )
            for machine_id in machine_ids
        )
    )
    machines: list[LabMachineItem] = []
    for machine_id, (status, status_error) in zip(machine_ids, statuses, strict=True):
        machine = document.machine(machine_id)
        routes = lab_routes.get(machine_id, [])
        machines.append(
            LabMachineItem(
                id=machine_id,
                label=machine.label if machine is not None else None,
                enabled=machine is not None and machine.enabled,
                configured=machine is not None,
                status_url=machine.status_url if machine is not None else None,
                routes=[_route_item(services, lab_route) for lab_route in routes],
                batch=_batch_items(routes, stats),
                status=status,
                status_error=status_error,
            )
        )
    return LabMachinesResponse(
        enabled=document.enabled,
        ready=ready,
        machines=machines,
        proxy_sync=proxy_sync or [],
    )


def _status_url(document: LabMachinesDocument, machine_id: str) -> str | None:
    machine = document.machine(machine_id)
    return machine.status_url if machine is not None else None


def _resolver(services: Any) -> LabMachineResolver | None:
    return getattr(services, "lab_machine_resolver", None)


def _machine_details(machine: LabMachine | None) -> dict[str, Any] | None:
    if machine is None:
        return None
    return {"enabled": machine.enabled, "label": machine.label, "status_url": machine.status_url}


async def _store_change(
    services: Any,
    op_store: Any,
    admin_id: str,
    change: Callable[[LabMachinesDocument], LabMachinesDocument],
) -> tuple[LabMachinesDocument, LabMachinesDocument]:
    """Apply *change* to the stored switches and publish the result; return (old, new).

    The row is read afresh, not taken from the snapshot, and written back only
    if it is still what was read (compare-and-set), so a write made meanwhile by
    another process is never lost: this one is refused with ``409`` instead.

    Raises:
        HTTPException: 503 without an operational store or when the row cannot
            be read; 409 when it changed meanwhile; whatever *change* raises.
    """
    resolver = _resolver(services)
    if resolver is None or op_store is None:
        raise HTTPException(
            status_code=503, detail="Lab machine switches need the operational store"
        )
    async with resolver.write_lock:
        try:
            row = await op_store.get_setting(LAB_MACHINES_SETTING_KEY)
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail="The lab machine switches could not be read; try again"
            ) from exc
        raw = row.get("value") if row is not None else None
        old = LabMachinesDocument()
        if raw is not None:
            try:
                old = decode_document(raw)
            except ValueError:
                # Unreadable, so every machine is off already; the write replaces it.
                logger.warning(
                    "Replacing unreadable lab machine switches",
                    extra={"event": "lab_machine_switches_invalid"},
                )
        new = change(old)
        encoded = encode_document(new)
        try:
            stored = await op_store.compare_and_set_setting(
                LAB_MACHINES_SETTING_KEY, raw, encoded, LAB_MACHINES_VALUE_TYPE, admin_id
            )
        except NotImplementedError:
            # A store without compare-and-set: this process's writes are still
            # serialized by the lock above.
            await op_store.set_setting(
                LAB_MACHINES_SETTING_KEY, encoded, LAB_MACHINES_VALUE_TYPE, admin_id
            )
            stored = True
        if not stored:
            raise HTTPException(
                status_code=409,
                detail="The lab machine switches changed while this change was made; reload and retry",
            )
        resolver.set_document(new)
    return old, new


async def _sync_proxies(
    services: Any, old: LabMachinesDocument, new: LabMachinesDocument
) -> list[LabMachineSyncResult]:
    """Tell each proxy whose machine's batch work a write turned on or off.

    Only where the machine's ``LOCAL_API_KEY`` may go (:func:`_key_origins`);
    a proxy elsewhere is not told, and its result says why.
    """
    targets: list[tuple[str, str, bool]] = []
    for machine_id in sorted(set(old.machines) | set(new.machines)):
        enabled = new.machine_enabled(machine_id)
        if enabled == old.machine_enabled(machine_id):
            continue
        # The address it has now, or, removed, the one it had.
        machine = new.machine(machine_id) or old.machine(machine_id)
        if machine is not None and machine.status_url:
            targets.append((machine_id, machine.status_url, enabled))
    if not targets:
        return []
    api_key = _api_key()
    key_origins = _key_origins(services, _lab_routes(services), api_key)

    async def _one(machine_id: str, status_url: str, enabled: bool) -> LabMachineSyncResult:
        refusal = _key_refusal(status_url, key_origins.get(machine_id, frozenset()))
        if refusal is not None:
            return LabMachineSyncResult(machine=machine_id, ok=False, error=refusal)
        try:
            await tell_proxy(status_url, enabled, api_key)
        except ProxyUnavailable as exc:
            return LabMachineSyncResult(machine=machine_id, ok=False, error=str(exc))
        except Exception:
            logger.warning(
                "lab machines: telling the proxy of %s failed", machine_id, exc_info=True
            )
            return LabMachineSyncResult(
                machine=machine_id, ok=False, error="The proxy could not be told."
            )
        return LabMachineSyncResult(machine=machine_id, ok=True)

    return list(await asyncio.gather(*(_one(*target) for target in targets)))


@router.get("/batch/lab-machines", response_model=LabMachinesResponse)
async def get_lab_machines(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    batch_store=Depends(get_batch_store),
) -> LabMachinesResponse:
    """Return the lab machine switches, each machine's lab routes, batch work and proxy status.

    The machines are every id a published route names and every id the switches
    hold. A machine the switches lack is listed with ``configured`` false, and is
    off. ``ready`` is false while the switches have not been read, when every
    machine counts as off. A proxy that cannot be read leaves ``status`` null and
    says why in ``status_error``.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    resolver = _resolver(services)
    if resolver is None:
        return await _view(services, batch_store, LabMachinesDocument(), ready=False)
    return await _view(services, batch_store, resolver.document(), ready=resolver.ready)


@router.patch("/batch/lab-machines", response_model=LabMachinesResponse)
async def update_lab_machines(
    payload: UpdateLabMachinesRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
    batch_store=Depends(get_batch_store),
) -> LabMachinesResponse:
    """Turn batch work on or off for every lab machine at once.

    Off, no lab route takes batch work whatever its machine's own switch, and
    each proxy that ran batch work is told to stop it.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    old, new = await _store_change(
        services, op_store, admin_id, lambda document: document.with_enabled(payload.enabled)
    )
    await log_admin_action(
        op_store,
        action="batch.lab_machines.update",
        actor=actor,
        target=AuditTarget("setting", LAB_MACHINES_SETTING_KEY),
        details={"old_enabled": old.enabled, "new_enabled": new.enabled},
    )
    proxy_sync = await _sync_proxies(services, old, new)
    return await _view(services, batch_store, new, ready=True, proxy_sync=proxy_sync)


@router.put("/batch/lab-machines/{machine_id}", response_model=LabMachinesResponse)
async def put_lab_machine(
    payload: PutLabMachineRequest,
    machine_id: str = _MACHINE_ID,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
    batch_store=Depends(get_batch_store),
) -> LabMachinesResponse:
    """Configure one lab machine: its own switch, its label and its proxy's status address.

    The machine runs batch work only while the global switch is on as well.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    machine = LabMachine(
        enabled=payload.enabled, label=payload.label, status_url=payload.status_url
    )
    old, new = await _store_change(
        services,
        op_store,
        admin_id,
        lambda document: document.with_machine(machine_id, machine),
    )
    await log_admin_action(
        op_store,
        action="batch.lab_machines.machine.update",
        actor=actor,
        target=AuditTarget("setting", LAB_MACHINES_SETTING_KEY),
        details={
            "machine_id": machine_id,
            "old": _machine_details(old.machine(machine_id)),
            "new": _machine_details(machine),
        },
    )
    proxy_sync = await _sync_proxies(services, old, new)
    return await _view(services, batch_store, new, ready=True, proxy_sync=proxy_sync)


@router.delete("/batch/lab-machines/{machine_id}", response_model=LabMachinesResponse)
async def delete_lab_machine(
    machine_id: str = _MACHINE_ID,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
    batch_store=Depends(get_batch_store),
) -> LabMachinesResponse:
    """Remove one lab machine's entry from the switches, which turns its batch work off.

    Its routes stay in the route table, listed as not configured.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """

    def remove(document: LabMachinesDocument) -> LabMachinesDocument:
        if document.machine(machine_id) is None:
            raise HTTPException(status_code=404, detail=f"Unknown lab machine: {machine_id}")
        return document.without_machine(machine_id)

    old, new = await _store_change(services, op_store, admin_id, remove)
    await log_admin_action(
        op_store,
        action="batch.lab_machines.machine.delete",
        actor=actor,
        target=AuditTarget("setting", LAB_MACHINES_SETTING_KEY),
        details={"machine_id": machine_id, "old": _machine_details(old.machine(machine_id))},
    )
    proxy_sync = await _sync_proxies(services, old, new)
    return await _view(services, batch_store, new, ready=True, proxy_sync=proxy_sync)
