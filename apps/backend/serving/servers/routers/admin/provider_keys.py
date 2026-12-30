"""Admin endpoints for runtime-managed upstream provider API keys."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request

from serving.adapters import dynamic_keys
from serving.admin.provider_key_probe import (
    ProviderKeyProbeError,
    probe_provider_key_with_existing_route,
)
from serving.audit import AuditActor, AuditTarget
from serving.config import app_config, nimbus_routes
from serving.config.settings import ROLE_RANK
from serving.schemas_admin import (
    AddProviderApiKeyRequest,
    AddProviderApiKeyResponse,
    DeleteProviderApiKeyResponse,
    DisableProviderEnvKeyRequest,
    DisableProviderEnvKeyResponse,
    EnableProviderEnvKeyRequest,
    EnableProviderEnvKeyResponse,
    ListProviderApiKeyProvidersResponse,
    ListProviderApiKeysResponse,
    ProviderApiKeyItem,
    ProviderKeyByRefRequest,
    ProviderKeyByRefResponse,
    RemoveProviderEnvKeyRequest,
    RemoveProviderEnvKeyResponse,
    SetProviderApiKeyMinRoleRequest,
    SetProviderApiKeyMinRoleResponse,
    SetProviderApiKeyStatusResponse,
    SetProviderEnvKeyMinRoleRequest,
    VerifyProviderApiKeyRequest,
    VerifyProviderApiKeyResponse,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_operational_store,
    get_services,
    verify_admin_access,
)
from serving.servers.routers.admin.provider_routes import _providers_serving_without_keys
from serving.servers.routers.admin.reauthentication import confirm_administrator
from serving.utils.logging import get_logger
from serving.utils.upstream_errors import mask_provider_key

router = APIRouter(prefix="/admin")

_REMOVED_ENV_KEY = "This environment key was removed. Set the provider key again to use it."

logger = get_logger(__name__)


def _stored_mask_shown(key_prefix: str) -> str:
    """A mask an env-key row stored, as Admin shows it now: its last 4 characters.

    The row keeps the mask of when it was written, and an older mask showed the
    first 8 and last 4 of a key of 16 or more characters; the key itself is not
    stored, so it cannot be masked again by :func:`mask_provider_key`.
    """
    head, sep, tail = key_prefix.rpartition("...")
    return f"...{tail}" if sep and head else key_prefix


def _known_key_providers() -> set[str]:
    return {
        dynamic_keys.normalize_key_provider(provider)
        for provider in dynamic_keys.get_known_providers()
    }


def _validate_provider(provider: str) -> None:
    """Reject providers that did not appear in the loaded model registry."""
    known = _known_key_providers()
    if provider not in known:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown provider {provider!r}. "
                f"Valid providers: {sorted(known) or '<none registered>'}"
            ),
        )


def _resolved_env_min_role(
    raw_key: str,
    key_hash: str,
    env_tiers: dict[str, str],
    db_tiers: dict[str, str],
) -> str:
    """Return the tier a credential is held at, from the persisted declarations.

    Mirrors ``dynamic_keys._resolve_min_role_locked`` — strictest declaration wins,
    ``"free"`` being the absence of one — but reads the DB maps this request already
    loaded instead of the in-process cache, so the view is right even when the cache
    has not been populated for this provider yet.
    """
    declared = [
        role for role in (env_tiers.get(key_hash), db_tiers.get(raw_key)) if role and role != "free"
    ]
    if not declared:
        return "free"
    return max(declared, key=lambda role: ROLE_RANK.get(role, 0))


@router.get("/provider-keys", response_model=ListProviderApiKeysResponse)
async def list_provider_keys(
    provider: str | None = None,
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListProviderApiKeysResponse:
    """List configured upstream provider API keys.

    Combines runtime DB rows with env-var-sourced keys discovered from the
    in-process adapter key pools. Raw secrets are never returned — every
    entry is masked.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    db_rows = await op_store.list_provider_keys(provider)
    db_raw_keys: dict[str, set[str]] = {}
    for row in db_rows:
        db_raw_keys.setdefault(row.provider, set())

    # Materialize the raw DB key strings keyed by provider so we can
    # subtract them from the live pool snapshot to identify env-only keys.
    providers_to_inspect: list[str]
    if provider is not None:
        providers_to_inspect = [provider]
    else:
        providers_to_inspect = sorted(dynamic_keys.get_known_providers())

    for prov in providers_to_inspect:
        try:
            db_raw_keys[prov] = set(await op_store.list_provider_keys_full(prov))
        except Exception as exc:
            raise HTTPException(503, f"Failed to load provider keys for {prov}: {exc}") from exc

    disabled_hashes: dict[str, set[str]] = {}
    removed_hashes: dict[str, set[str]] = {}
    env_min_roles: dict[str, dict[str, str]] = {}
    db_min_roles: dict[str, dict[str, str]] = {}
    db_key_values: dict[str, dict[str, str]] = {}
    env_reservations: dict[str, list[tuple[str, str, str]]] = {}
    for prov in providers_to_inspect:
        try:
            disabled_hashes[prov] = set(await op_store.list_disabled_provider_env_key_hashes(prov))
            removed_hashes[prov] = set(await op_store.list_removed_provider_env_key_hashes(prov))
            # Env reservations are keyed by the key's full hash, so they are read
            # from the DB rather than from the (truncated) list ids. Both maps come
            # from the DB rather than from the in-process cache: a provider can be
            # known before anything loads its declarations (a definition listed on
            # another worker, say), and a view that understated a stored reservation
            # would be the one place an admin cannot notice the difference.
            env_min_roles[prov] = dict(await op_store.list_provider_env_key_min_roles(prov))
            db_min_roles[prov] = dict(await op_store.list_provider_key_min_roles(prov))
            # Which rows name the same credential — needed to report the tier the
            # pool enforces rather than each row's own declaration.
            db_key_values[prov] = dict(await op_store.list_provider_key_values(prov))
            env_reservations[prov] = list(await op_store.list_provider_env_key_reservations(prov))
        except Exception as exc:
            raise HTTPException(503, f"Failed to load provider keys for {prov}: {exc}") from exc

    keys: list[ProviderApiKeyItem] = []
    for row in db_rows:
        # A disabled row is in no pool, so there is no enforced tier to report:
        # show what it declares, which is what re-enabling it would contribute.
        raw = db_key_values.get(row.provider, {}).get(row.id)
        if row.status == "active" and raw is not None:
            enforced = _resolved_env_min_role(
                raw,
                dynamic_keys.env_key_hash(raw),
                env_min_roles.get(row.provider, {}),
                db_min_roles.get(row.provider, {}),
            )
        else:
            enforced = row.min_role
        keys.append(
            ProviderApiKeyItem(
                id=row.id,
                provider=row.provider,
                key_prefix=row.key_prefix,
                label=row.label,
                source="db",
                status=row.status,
                created_at=row.created_at,
                min_role=enforced,  # type: ignore[arg-type]
                declared_min_role=row.min_role,  # type: ignore[arg-type]
            )
        )

    for prov in providers_to_inspect:
        for raw in dynamic_keys.env_key_candidates(prov):
            raw_hash = dynamic_keys.env_key_hash(raw)
            # Normally an env key shadowed by a DB row is not listed twice — the DB
            # row is the manageable record for that credential. An env *reservation*
            # is the exception: it is a separate declaration the resolver still
            # enforces, and it is cleared through the env endpoint, so hiding it
            # would leave a live restriction with no way to see or lift it.
            shadowed = raw in db_raw_keys.get(prov, set())
            if shadowed and raw_hash not in env_min_roles.get(prov, {}):
                continue
            if raw_hash in disabled_hashes.get(prov, set()) or dynamic_keys.is_env_key_disabled(
                prov,
                raw_hash,
            ):
                continue
            keys.append(
                ProviderApiKeyItem(
                    id=dynamic_keys.env_key_id(raw),
                    provider=prov,
                    key_prefix=mask_provider_key(raw),
                    label=None,
                    source="env",
                    status="active",
                    created_at=None,
                    # The tier the pool enforces: the resolved one, derived here
                    # from the persisted declarations by the same rule the pool
                    # uses (strictest wins). A duplicate DB row declaring something
                    # stricter for this credential must not be reported as shared.
                    min_role=_resolved_env_min_role(  # type: ignore[arg-type]
                        raw,
                        raw_hash,
                        env_min_roles.get(prov, {}),
                        db_min_roles.get(prov, {}),
                    ),
                    # Surfaced only so its reservation can be seen and lifted; the
                    # DB row holding the same credential owns enable/disable/delete.
                    declared_min_role=env_min_roles.get(prov, {}).get(  # type: ignore[arg-type]
                        raw_hash, "free"
                    ),
                    reservation_only=shadowed,
                )
            )

    # Disabled env keys are no longer in any pool, so surface them from the
    # tombstone table with their masked prefix and an enable affordance. A
    # tombstone shadowed by an active DB row holding the same value is stale —
    # that key is live, and listing it twice (once active, once disabled) is
    # what the entry would otherwise say.
    for prov in providers_to_inspect:
        try:
            tombstones = await op_store.list_disabled_provider_env_keys(prov)
        except Exception as exc:
            raise HTTPException(503, f"Failed to load provider keys for {prov}: {exc}") from exc
        active_db_hashes = {dynamic_keys.env_key_hash(raw) for raw in db_raw_keys.get(prov, set())}
        # A removed key stays tombstoned so pools exclude it, but it is not a
        # disable the admin can undo — unless configuration holds the credential
        # again, in which case Enable is how it comes back.
        configured = dynamic_keys.configured_env_key_hashes(prov)
        removed = removed_hashes.get(prov, set())
        for key_hash, key_prefix in tombstones:
            if key_hash in active_db_hashes:
                continue
            if key_hash in removed and key_hash not in configured:
                continue
            keys.append(
                ProviderApiKeyItem(
                    id=f"env:{key_hash[:32]}",
                    provider=prov,
                    key_prefix=_stored_mask_shown(key_prefix),
                    label=None,
                    source="env",
                    status="disabled",
                    created_at=None,
                    # Out of every pool while tombstoned, so there is no enforced
                    # tier — its own declaration is what re-enabling would restore.
                    min_role=env_min_roles.get(prov, {}).get(key_hash, "free"),  # type: ignore[arg-type]
                    declared_min_role=env_min_roles.get(prov, {}).get(  # type: ignore[arg-type]
                        key_hash, "free"
                    ),
                )
            )

    # Finally, reservations whose credential is not configured anywhere right now.
    # The row persists on purpose — a reservation outlives its key leaving rotation,
    # so restoring the env var brings the tier back with it — but a row that no
    # listed entry accounts for is a live constraint the admin can neither see nor
    # lift. The stored prefix is all there is to show: the raw value cannot be
    # recovered while nothing is configured with it.
    listed_ids = {item.id for item in keys}
    for prov in providers_to_inspect:
        for key_hash, key_prefix, min_role in env_reservations.get(prov, []):
            env_id = f"env:{key_hash[:32]}"
            if env_id in listed_ids:
                continue
            keys.append(
                ProviderApiKeyItem(
                    id=env_id,
                    provider=prov,
                    key_prefix=_stored_mask_shown(key_prefix),
                    label=None,
                    source="env",
                    # Neither active nor disabled: the credential is simply absent.
                    status="absent",
                    created_at=None,
                    min_role=min_role,  # type: ignore[arg-type]
                    declared_min_role=min_role,  # type: ignore[arg-type]
                    # Nothing to enable or disable — only the reservation is actionable.
                    reservation_only=True,
                )
            )

    return ListProviderApiKeysResponse(provider=provider, keys=keys)


@router.get("/provider-keys/providers", response_model=ListProviderApiKeyProvidersResponse)
async def list_provider_key_providers(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListProviderApiKeyProvidersResponse:
    """List providers that support runtime-managed API keys.

    ``serves_without_key`` names those that serve without a key now: custom
    providers recorded as taking none, which have no key yet.
    """
    providers = sorted(_known_key_providers())
    serving_without_key = await _providers_serving_without_keys(op_store, providers)
    return ListProviderApiKeyProvidersResponse(
        providers=providers,
        serves_without_key=[provider for provider in providers if provider in serving_without_key],
    )


@router.post("/provider-keys/verify", response_model=VerifyProviderApiKeyResponse)
async def verify_provider_key(
    payload: VerifyProviderApiKeyRequest,
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
) -> VerifyProviderApiKeyResponse:
    """Verify a provider API key against an existing registered provider route."""
    _validate_provider(payload.provider)

    api_key = payload.api_key.strip()
    if not api_key:
        raise HTTPException(422, "api_key must not be blank")

    try:
        await probe_provider_key_with_existing_route(
            services,
            provider=payload.provider,
            api_key=api_key,
        )
    except ProviderKeyProbeError as exc:
        raise HTTPException(status_code=400, detail=exc.detail) from exc
    return VerifyProviderApiKeyResponse(ok=True)


@router.post("/provider-keys", response_model=AddProviderApiKeyResponse, status_code=201)
async def add_provider_key(
    payload: AddProviderApiKeyRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> AddProviderApiKeyResponse:
    """Persist a new provider API key and inject it into matching pools."""
    if not op_store:
        raise HTTPException(500, "Database not configured")

    _validate_provider(payload.provider)

    api_key = payload.api_key.strip()
    if not api_key:
        raise HTTPException(422, "api_key must not be blank")

    key_id = await op_store.add_provider_key(
        provider=payload.provider,
        api_key=api_key,
        label=payload.label,
        created_by=admin_id,
        min_role=payload.min_role,
    )

    # Refresh the tier cache from the row just written, then attach: the attach
    # ends in the reconciliation sweep, so the key enters the pools already at its
    # resolved tier rather than untiered for a window.
    await _refresh_db_key_tiers(
        op_store,
        payload.provider,
        fallback=(api_key, payload.min_role),
    )
    # Adding a credential states that it should serve traffic, and
    # ``add_key_to_provider`` below puts it straight into the pools — so a
    # tombstone left over from an earlier env-key disable has to go, or the key
    # runs live while a disabled record still exists for it. Only once the row is
    # stored: clearing it puts the env copy back in service.
    await _clear_env_tombstone_for_key(op_store, payload.provider, api_key, actor)
    pools_updated = dynamic_keys.add_key_to_provider(payload.provider, api_key)
    if pools_updated == 0:
        # The key is persisted but no live adapter accepted it, so it will not
        # be used for inference. Surface it loudly instead of reporting success.
        logger.warning(
            "provider key for %r persisted but attached to 0 pools - no "
            "multi-key-capable adapter is registered for this provider; the "
            "key will NOT be used for inference",
            payload.provider,
        )

    await log_admin_action(
        op_store,
        action="add_provider_key",
        actor=actor,
        target=AuditTarget("provider_key", key_id),
        details={
            "id": key_id,
            "provider": payload.provider,
            "key_prefix": mask_provider_key(api_key),
            "label": payload.label,
            "min_role": payload.min_role,
            "pools_updated": pools_updated,
        },
    )

    rows = await op_store.list_provider_keys(payload.provider)
    new_row = next((r for r in rows if r.id == key_id), None)
    if new_row is None:
        raise HTTPException(500, "Failed to read back inserted key")

    return AddProviderApiKeyResponse(
        key=ProviderApiKeyItem(
            id=new_row.id,
            provider=new_row.provider,
            key_prefix=new_row.key_prefix,
            label=new_row.label,
            source="db",
            status=new_row.status,
            created_at=new_row.created_at,
            # Same split the list view reports: what the pool now enforces, and what
            # this row declares. The raw key is in hand, so the enforced value is
            # exact — another record may declare something stricter for it.
            min_role=dynamic_keys.resolve_key_min_role(  # type: ignore[arg-type]
                payload.provider, api_key
            ),
            declared_min_role=new_row.min_role,  # type: ignore[arg-type]
        ),
        pools_updated=pools_updated,
    )


@router.post("/provider-keys/disable-env", response_model=DisableProviderEnvKeyResponse)
async def disable_provider_env_key(
    payload: DisableProviderEnvKeyRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> DisableProviderEnvKeyResponse:
    """Persistently disable an env-sourced provider API key."""
    if not op_store:
        raise HTTPException(500, "Database not configured")

    _validate_provider(payload.provider)

    try:
        db_raw_keys = set(await op_store.list_provider_keys_full(payload.provider))
    except Exception as exc:
        raise HTTPException(
            503,
            f"Failed to load provider keys for {payload.provider}: {exc}",
        ) from exc

    target_key: str | None = None
    for raw in dynamic_keys.env_key_candidates(payload.provider):
        if raw in db_raw_keys:
            continue
        if dynamic_keys.env_key_id(raw) == payload.env_key_id:
            target_key = raw
            break

    if target_key is None:
        raise HTTPException(404, "Env provider key not found")

    target_hash = dynamic_keys.env_key_hash(target_key)
    if await _is_removed_env_key(op_store, payload.provider, target_hash):
        raise HTTPException(409, _REMOVED_ENV_KEY)

    pools_updated = await _tombstone_env_key(
        op_store, payload.provider, target_key, admin_id, actor
    )

    return DisableProviderEnvKeyResponse(
        id=payload.env_key_id,
        provider=payload.provider,
        pools_updated=pools_updated,
    )


async def _tombstone_env_key(
    op_store, provider: str, raw_key: str, admin_id: str, actor: AuditActor
) -> int:
    """Record the disable tombstone for *raw_key* and drop it from the pools.

    Shared by the ``disable-env`` endpoint — which resolves the raw value from
    an ``env:{hash}`` id — and the by-ref path, which already holds it. Returns
    the number of pools the key was removed from.
    """
    key_hash = dynamic_keys.env_key_hash(raw_key)
    key_prefix = mask_provider_key(raw_key)
    await op_store.disable_provider_env_key(
        provider=provider,
        key_hash=key_hash,
        key_prefix=key_prefix,
        disabled_by=admin_id,
    )
    pools_updated = dynamic_keys.disable_env_key_for_provider(provider, raw_key, key_hash)

    await log_admin_action(
        op_store,
        action="disable_provider_env_key",
        actor=actor,
        target=AuditTarget("provider_key", dynamic_keys.env_key_id(raw_key)),
        details={
            "id": dynamic_keys.env_key_id(raw_key),
            "provider": provider,
            "key_prefix": key_prefix,
            "pools_updated": pools_updated,
        },
    )
    return pools_updated


async def _is_removed_env_key(op_store, provider: str, key_hash: str) -> bool:
    """Whether an env key was removed and is not configured again.

    Its reservation was dropped with it, so enabling it would open it to every
    tier. Disabling it would replace the record that it was removed.
    """
    try:
        removed_hashes = set(await op_store.list_removed_provider_env_key_hashes(provider))
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc
    return key_hash in removed_hashes and key_hash not in dynamic_keys.configured_env_key_hashes(
        provider
    )


@router.post("/provider-keys/enable-env", response_model=EnableProviderEnvKeyResponse)
async def enable_provider_env_key(
    payload: EnableProviderEnvKeyRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> EnableProviderEnvKeyResponse:
    """Re-enable a previously disabled env-sourced provider API key."""
    if not op_store:
        raise HTTPException(500, "Database not configured")

    _validate_provider(payload.provider)

    try:
        tombstones = await op_store.list_disabled_provider_env_keys(payload.provider)
    except Exception as exc:
        raise HTTPException(
            503,
            f"Failed to load provider keys for {payload.provider}: {exc}",
        ) from exc

    # The list view exposes a truncated id (``env:{hash[:32]}``); recover the
    # full hash from the tombstone rows so we can clear the right one.
    target_hash: str | None = None
    for key_hash, _prefix in tombstones:
        if f"env:{key_hash[:32]}" == payload.env_key_id:
            target_hash = key_hash
            break

    if target_hash is None:
        raise HTTPException(404, "Disabled env provider key not found")

    if await _is_removed_env_key(op_store, payload.provider, target_hash):
        raise HTTPException(409, _REMOVED_ENV_KEY)

    pools_updated = await _clear_env_tombstone(op_store, payload.provider, target_hash, actor)

    return EnableProviderEnvKeyResponse(
        id=payload.env_key_id,
        provider=payload.provider,
        pools_updated=pools_updated,
    )


async def _resolve_removable_env_key(
    op_store,
    provider: str,
    env_key_id: str,
) -> tuple[str, str, str | None]:
    """Return ``(key_hash, key_prefix, raw_key)`` for an env key that can be removed.

    ``raw_key`` is None when a disabled key's value can no longer be recovered
    from adapter config. An active database row holding the credential is
    refused: that row is the one to delete.
    """
    try:
        db_raw_keys = set(await op_store.list_provider_keys_full(provider))
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc

    shadowed = False
    for raw in dynamic_keys.env_key_candidates(provider):
        if dynamic_keys.env_key_id(raw) != env_key_id:
            continue
        if raw in db_raw_keys:
            shadowed = True
            continue
        return (dynamic_keys.env_key_hash(raw), mask_provider_key(raw), raw)

    if shadowed:
        raise HTTPException(
            409,
            "A database key holds this credential. Delete that key instead.",
        )

    try:
        tombstones = await op_store.list_disabled_provider_env_keys(provider)
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc
    for key_hash, key_prefix in tombstones:
        if f"env:{key_hash[:32]}" == env_key_id:
            return (key_hash, key_prefix, dynamic_keys.find_env_key_by_hash(provider, key_hash))

    raise HTTPException(404, "Env provider key not found")


@dataclass(frozen=True)
class _StrandedRoutes:
    """Catalog models a removal would leave with a required route and no key of its own."""

    #: Their routes fall back to this provider's other keys at boot, so they
    #: serve only if it has one.
    on_provider_keys: list[str]
    #: ``(model id, the provider the route draws keys from)`` for routes whose
    #: key provider does not own the cleared setting: the registry has no other
    #: keys to give them, so the model is skipped at restart whatever the
    #: provider being edited holds.
    on_other_provider: list[tuple[str, str]]

    def __bool__(self) -> bool:
        return bool(self.on_provider_keys or self.on_other_provider)


def _catalog_models_left_keyless(cleared: set[str]) -> _StrandedRoutes:
    """Find the catalog routes that have no key of their own once *cleared* is blank.

    Read from the catalog the next restart registers, judged the way the
    registry judges it. A route that still names a configured setting keeps its
    own key. One that names only cleared or blank settings falls back to the
    other keys of the provider whose pool it draws on
    (:func:`registry.route_key_provider`), and only if that provider owns one
    of the cleared settings; otherwise it is stranded outright.

    Fails closed: a catalog that cannot be read or judged raises 503 rather
    than letting a removal through unchecked.
    """
    from serving.adapters import dynamic_keys as keys
    from serving.config.documents import get as get_document
    from serving.servers.registry import _template_var, route_key_provider

    def keeps_a_key(ref: object) -> bool:
        var = _template_var(ref)
        if var is None:
            return isinstance(ref, str) and bool(ref.strip())
        return var not in cleared and bool((app_config.configured_value(var) or "").strip())

    on_provider_keys: list[str] = []
    on_other_provider: list[tuple[str, str]] = []
    try:
        catalog = get_document("models", configured=True)
        models = catalog.get("models") if isinstance(catalog, dict) else None
        for model in models if isinstance(models, list) else []:
            if not isinstance(model, dict):
                continue
            raw_routes = model.get("route")
            if raw_routes is not None and not isinstance(raw_routes, list):
                continue
            for route in raw_routes or [{}]:
                if not isinstance(route, dict) or route.get("optional"):
                    continue
                refs = route.get("api_keys")
                if not isinstance(refs, list):
                    refs = [route.get("api_key") or model.get("api_key")]
                named = {var for ref in refs if (var := _template_var(ref)) in cleared}
                if not named or any(keeps_a_key(ref) for ref in refs):
                    continue
                model_id = str(model.get("id"))
                key_provider = route_key_provider(model, route)
                if named & set(keys.provider_env_key_setting_names(key_provider)):
                    on_provider_keys.append(model_id)
                else:
                    on_other_provider.append((model_id, key_provider))
                break
    except Exception as exc:
        logger.warning(
            "Could not check the model catalog before removing a provider key", exc_info=True
        )
        raise HTTPException(
            503, "Could not read the model catalog to check which models use this key"
        ) from exc
    return _StrandedRoutes(on_provider_keys, on_other_provider)


async def _provider_keeps_another_key(op_store, provider: str, key_hash: str) -> bool:
    """Whether *provider* has a key other than *key_hash* to serve a keyless route.

    Another configured key setting that is not tombstoned, or an active Keys-tab
    key: what a catalog route whose own key setting was cleared serves on after
    a restart.
    """
    try:
        if await op_store.list_provider_keys_full(provider):
            return True
        disabled = set(await op_store.list_disabled_provider_env_key_hashes(provider))
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc
    others = dynamic_keys.configured_env_key_hashes(provider) - disabled - {key_hash}
    return bool(others)


@router.post("/provider-keys/remove-env", response_model=RemoveProviderEnvKeyResponse)
async def remove_provider_env_key(
    payload: RemoveProviderEnvKeyRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> RemoveProviderEnvKeyResponse:
    """Remove an env-sourced provider key so the environment cannot restore it.

    Disable leaves the saved setting and lists the key so it can be turned back
    on. Remove blanks every saved setting that currently holds the credential —
    an empty row beats the environment — and tombstones the hash as removed, so
    the key leaves the list and every worker's pools. Nothing is tombstoned when
    clearing the setting is refused.

    A catalog route that names a cleared setting keeps serving on the
    provider's other keys after a restart (the registry treats an
    administrator-cleared key setting as removed, not missing). Removal is
    refused with 409 when such a route would have nothing to serve on: the
    provider has no other key, or the route draws keys from a provider that
    does not own the setting (the registry skips both kinds at restart).
    Disable the key instead, or add another first.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    _validate_provider(payload.provider)
    key_hash, key_prefix, raw_key = await _resolve_removable_env_key(
        op_store,
        payload.provider,
        payload.env_key_id,
    )

    cleared = dynamic_keys.provider_settings_holding_key(payload.provider, key_hash)
    if cleared:
        stranded = _catalog_models_left_keyless(set(cleared))
        if stranded.on_other_provider:
            models = ", ".join(
                f"{model_id} (its route uses {key_provider} keys)"
                for model_id, key_provider in stranded.on_other_provider
            )
            raise HTTPException(
                409,
                f"The model catalog names {', '.join(cleared)} for {models}. Those "
                f"routes cannot fall back to other {payload.provider} keys, so the "
                "models would stop at the next restart. Disable this key instead, "
                "or change those routes first.",
            )
        if stranded.on_provider_keys and not await _provider_keeps_another_key(
            op_store, payload.provider, key_hash
        ):
            raise HTTPException(
                409,
                f"The model catalog names {', '.join(cleared)} for "
                f"{', '.join(stranded.on_provider_keys)}, and {payload.provider} has no "
                "other key to serve them after a restart. Disable this key instead, "
                "or add another key first.",
            )
        try:
            await app_config.update(dict.fromkeys(cleared, ""), updated_by=admin_id)
        except app_config.ConfigUpdateError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    await op_store.disable_provider_env_key(
        provider=payload.provider,
        key_hash=key_hash,
        key_prefix=key_prefix,
        disabled_by=admin_id,
        removed=True,
    )
    pools_updated = (
        dynamic_keys.disable_env_key_for_provider(payload.provider, raw_key, key_hash)
        if raw_key
        else 0
    )
    await op_store.set_provider_env_key_min_role(
        provider=payload.provider,
        key_hash=key_hash,
        key_prefix=key_prefix,
        min_role="free",
        updated_by=admin_id,
    )
    dynamic_keys.set_env_key_min_role(payload.provider, key_hash, "free")

    await log_admin_action(
        op_store,
        action="remove_provider_env_key",
        actor=actor,
        target=AuditTarget("provider_key", payload.env_key_id),
        details={
            "id": payload.env_key_id,
            "provider": payload.provider,
            "key_prefix": key_prefix,
            "pools_updated": pools_updated,
            "cleared_settings": cleared,
        },
    )

    return RemoveProviderEnvKeyResponse(
        id=payload.env_key_id,
        provider=payload.provider,
        pools_updated=pools_updated,
        cleared_settings=cleared,
    )


async def _refresh_db_key_tiers(
    op_store,
    provider: str,
    *,
    fallback: tuple[str, str] | None = None,
) -> str | None:
    """Re-read the provider's DB-declared tiers and reconcile the live pools.

    Called after every mutation that can change them (add, re-tier, disable,
    enable, delete). The table is the authority — reading it back is what makes two
    rows declaring tiers for one raw value resolve correctly, and what stops a
    departing row's reservation from outliving it.

    ``fallback`` is ``(raw_key, min_role)`` for the declaration this request just
    persisted. When the read fails it is applied directly, because "the pools keep
    their previous tiers" is *not* uniformly safe: a ``free``→``pro`` re-tier would
    keep serving the key to free callers, and a newly added reserved key is attached
    straight into rotation with no declaration at all, so it would enter as shared.
    Applying the known declaration cannot widen anything — it never relaxes a
    stricter cached tier — so the reservation the caller was told about is enforced
    even on a degraded read.

    Removals pass no fallback: which declaration should survive depends on the rows
    that remain, which only the read can say, and guessing could relax a reservation
    another row still holds. Those keep their stricter cached tier until the next
    successful read.

    Returns None when the authoritative read succeeded — the normal case, and the
    only one where the persisted state is fully in force. When it failed, returns the
    tier now enforced for the fallback key, which equals what was written for a
    tightening and *differs* for a relaxation the fallback refused to apply. Callers
    that promised the caller a specific tier must check it.
    """
    try:
        tiers = await op_store.list_provider_key_min_roles(provider)
    except Exception as exc:
        if fallback is not None:
            raw_key, min_role = fallback
            applied = dynamic_keys.declare_db_key_min_role_no_relax(provider, raw_key, min_role)
            logger.warning(
                "failed to refresh DB key tier reservations for provider=%r; applied the "
                "just-written tier %r directly (enforcing %r) — other keys keep their "
                "cached tiers until the next read: %s",
                provider,
                min_role,
                applied,
                exc,
            )
            return applied
        logger.warning(
            "failed to refresh DB key tier reservations for provider=%r; "
            "live pools keep their current tiers: %s",
            provider,
            exc,
        )
        return
    dynamic_keys.load_db_key_min_roles(provider, tiers)


async def _resolve_env_key_id(
    op_store,
    provider: str,
    env_key_id: str,
) -> tuple[str, str, str | None]:
    """Resolve an ``env:{hash32}`` id to ``(full_hash, key_prefix, raw_key)``.

    The list view exposes a truncated hash, so the full one is recovered either
    from the live/candidate env keys (hashing the raw value) or — for a key that
    is currently disabled and therefore absent from every pool — from the
    tombstone rows, in which case ``raw_key`` is None. Raises 404 when the id
    matches no env key of *provider*.
    """
    # Deliberately not filtered by the provider's DB key values. An env id is the
    # key's hash, so it names one credential unambiguously, and the env-side
    # declaration is a separate record from any DB row that happens to hold the
    # same secret — both are combined by the resolver. Skipping shadowed values
    # would make an env reservation unclearable while it was still enforced.
    for raw in dynamic_keys.env_key_candidates(provider):
        if dynamic_keys.env_key_id(raw) == env_key_id:
            return (dynamic_keys.env_key_hash(raw), mask_provider_key(raw), raw)

    try:
        tombstones = await op_store.list_disabled_provider_env_keys(provider)
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc
    for key_hash, key_prefix in tombstones:
        if f"env:{key_hash[:32]}" == env_key_id:
            # Disabled: the raw value may still be recoverable from adapter
            # config, but the reservation is stored either way and applies when
            # the key is re-enabled.
            return (key_hash, key_prefix, dynamic_keys.find_env_key_by_hash(provider, key_hash))

    # Last: a reservation whose credential is not configured anywhere. The row is
    # durable on purpose — a reservation outlives its key leaving rotation — so it
    # has to stay clearable while nothing holds the key, or the constraint silently
    # applies again the moment the env var comes back.
    try:
        reservations = await op_store.list_provider_env_key_reservations(provider)
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc
    for key_hash, key_prefix, _min_role in reservations:
        if f"env:{key_hash[:32]}" == env_key_id:
            return (key_hash, key_prefix, dynamic_keys.find_env_key_by_hash(provider, key_hash))

    raise HTTPException(404, "Env provider key not found")


@router.post("/provider-keys/min-role-env", response_model=SetProviderApiKeyMinRoleResponse)
async def set_provider_env_key_min_role(
    request: Request,
    payload: SetProviderEnvKeyMinRoleRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> SetProviderApiKeyMinRoleResponse:
    """Reserve an env-sourced provider key for a tier (or release it to all).

    Same semantics as the DB-key endpoint, addressed by hash because an env
    credential has no row of its own — the same way ``disable-env`` tombstones
    one. The reservation therefore survives the key leaving rotation (disabled,
    or its env var temporarily removed) and is re-applied when it returns, and at
    boot before any request is served.

    Confirmed as for the DB-key endpoint: an unknown key is refused first, then
    the signed-in administrator confirms (``ADMIN_TOKEN`` cannot).
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    _validate_provider(payload.provider)

    key_hash, key_prefix, _raw = await _resolve_env_key_id(
        op_store,
        payload.provider,
        payload.env_key_id,
    )
    await confirm_administrator(
        request,
        op_store,
        payload.password,
        action=f"Changing which roles {payload.provider} key {key_prefix} serves",
    )

    await op_store.set_provider_env_key_min_role(
        provider=payload.provider,
        key_hash=key_hash,
        key_prefix=key_prefix,
        min_role=payload.min_role,
        updated_by=admin_id,
    )
    pools_updated = dynamic_keys.set_env_key_min_role(
        payload.provider,
        key_hash,
        payload.min_role,
    )

    await log_admin_action(
        op_store,
        action="set_provider_env_key_min_role",
        actor=actor,
        target=AuditTarget("provider_key", payload.env_key_id),
        details={
            "id": payload.env_key_id,
            "provider": payload.provider,
            "key_prefix": key_prefix,
            "min_role": payload.min_role,
            "pools_updated": pools_updated,
        },
    )

    return SetProviderApiKeyMinRoleResponse(
        id=payload.env_key_id,
        provider=payload.provider,
        min_role=payload.min_role,
        pools_updated=pools_updated,
    )


async def _clear_env_tombstone_for_key(
    op_store,
    provider: str,
    raw_key: str,
    actor: AuditActor,
) -> bool:
    """Clear the tombstone for *raw_key* if it carries one. Returns True if so.

    Unlike :func:`_clear_env_tombstone` this is a no-op — no store write, no
    audit entry — when the key was never disabled, so it is safe to call on
    every add. An env copy that was removed stays removed: the added row serves
    the value on its own, and nothing serves it once that row is gone. A store
    failure is logged and leaves the env copy disabled: the row is already
    stored and serves the value, so the add must not fail.
    """
    key_hash = dynamic_keys.env_key_hash(raw_key)
    try:
        tombstones = await op_store.list_disabled_provider_env_keys(provider)
        removed = await _is_removed_env_key(op_store, provider, key_hash)
        tombstoned = any(key_hash == existing for existing, _prefix in tombstones)
        if removed or (not tombstoned and not dynamic_keys.is_env_key_disabled(provider, key_hash)):
            return False
        await _clear_env_tombstone(op_store, provider, key_hash, actor)
    except Exception as exc:
        logger.warning(
            "failed to clear the disabled env copy of a key added for provider=%r: %s",
            provider,
            exc,
        )
        return False
    return True


async def _clear_env_tombstone(op_store, provider: str, key_hash: str, actor: AuditActor) -> int:
    """Drop the tombstone for *key_hash* and put the key back in its pools.

    *key_hash* is the full hash, not the truncated ``key_ref`` form. Returns the
    number of pools the key was re-added to.
    """
    await op_store.enable_provider_env_key(provider, key_hash)
    pools_updated = dynamic_keys.enable_env_key_for_provider(provider, key_hash)

    await log_admin_action(
        op_store,
        action="enable_provider_env_key",
        actor=actor,
        target=AuditTarget("provider_key", f"env:{key_hash[:32]}"),
        details={
            "id": f"env:{key_hash[:32]}",
            "provider": provider,
            "pools_updated": pools_updated,
        },
    )
    return pools_updated


@dataclass
class _KeyRefTargets:
    """Every source one credential is reachable from, with its current state.

    A raw key can be configured in more than one place at once — an env var and
    a DB row, several DB rows, or a route-bound row whose value also lives in
    the adapter's static config. Toggling only the first source found leaves the
    key live through the others while a disabled record exists for it, which the
    quota dashboard then renders as a second card for the same key.
    """

    db_ids: list[str]
    """DB rows holding this credential that are currently active."""

    disabled_db_ids: list[str]
    """DB rows holding this credential that are currently disabled."""

    raw_key: str | None
    """The raw credential, when it is still recoverable from a live source."""

    env_hash: str | None
    """Full env-key hash when the credential also has a static/env copy."""

    env_disabled: bool
    """True when the static/env copy carries a disable tombstone."""

    @property
    def source(self) -> Literal["db", "env"]:
        """Primary source label for the response body."""
        return "db" if (self.db_ids or self.disabled_db_ids) else "env"

    @property
    def all_active(self) -> bool:
        return not self.disabled_db_ids and not self.env_disabled

    @property
    def all_disabled(self) -> bool:
        return not self.db_ids and (self.env_hash is None or self.env_disabled)


async def _resolve_key_ref(op_store, provider: str, key_ref: str) -> _KeyRefTargets:
    """Resolve an opaque ``key_ref`` to every source that holds the credential.

    A raw value can be recorded as several DB rows *and* as a static/env
    credential at the same time; all of them are reported, because disabling
    only one leaves the key serving traffic through the others. Raises 404 when
    the ref matches no key of *provider*.
    """
    try:
        db_rows = await op_store.list_provider_keys(provider)
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc

    try:
        tombstones = await op_store.list_disabled_provider_env_keys(provider)
    except Exception as exc:
        raise HTTPException(503, f"Failed to load provider keys for {provider}: {exc}") from exc
    disabled_hashes = {key_hash for key_hash, _prefix in tombstones}

    raw_key: str | None = None
    db_ids: list[str] = []
    disabled_db_ids: list[str] = []
    for row in db_rows:
        target = await op_store.get_provider_key_full(row.id)
        if target is None:
            continue
        raw = target[1]
        if dynamic_keys.env_key_hash(raw)[:32] != key_ref:
            continue
        raw_key = raw
        if row.status == "disabled":
            disabled_db_ids.append(row.id)
        else:
            db_ids.append(row.id)

    if raw_key is None:
        for raw in dynamic_keys.env_key_candidates(provider):
            if dynamic_keys.env_key_hash(raw)[:32] == key_ref:
                raw_key = raw
                break

    env_hash: str | None = None
    env_disabled = False
    if raw_key is not None:
        candidate_hash = dynamic_keys.env_key_hash(raw_key)
        env_disabled = candidate_hash in disabled_hashes or dynamic_keys.is_env_key_disabled(
            provider, candidate_hash
        )
        # Only a static/env-configured value has a copy the DB status cannot
        # reach. A dashboard-added key lives in the pool solely because it was
        # injected from its row, so it needs no tombstone.
        if (
            env_disabled
            or raw_key in dynamic_keys.configured_env_keys_for_provider(provider)
            or dynamic_keys.is_active_env_static_key(provider, raw_key)
        ):
            env_hash = candidate_hash
    else:
        for key_hash in disabled_hashes:
            if key_hash[:32] == key_ref:
                env_hash = key_hash
                env_disabled = True
                break

    if not db_ids and not disabled_db_ids and env_hash is None:
        raise HTTPException(404, "Provider key not found")

    return _KeyRefTargets(
        db_ids=db_ids,
        disabled_db_ids=disabled_db_ids,
        raw_key=raw_key,
        env_hash=env_hash,
        env_disabled=env_disabled,
    )


async def _reserve_env_copy(
    op_store, provider: str, key_id: str, raw_key: str, admin_id: str
) -> str | None:
    """Reserve the env copy of a key for the tier of its active row *key_id*.

    Called before the row is disabled or deleted, which ends its reservation while
    the copy stays in service or can be enabled. Only an administrator's confirmed
    change opens a reserved key to more roles, so the copy is reserved first: if the
    next write fails, the key stays reserved. Returns the tier if it was written.
    """
    min_role = await op_store.get_provider_key_min_role(key_id) or "free"
    if min_role == "free":
        return None
    key_hash = dynamic_keys.env_key_hash(raw_key)
    sources = await _resolve_key_ref(op_store, provider, key_hash[:32])
    if key_id not in sources.db_ids or sources.env_hash is None:
        return None
    if await _is_removed_env_key(op_store, provider, key_hash):
        return None
    reserved = (await op_store.list_provider_env_key_min_roles(provider)).get(key_hash, "free")
    if ROLE_RANK.get(min_role, 0) <= ROLE_RANK.get(reserved, 0):
        return None
    await op_store.set_provider_env_key_min_role(
        provider=provider,
        key_hash=key_hash,
        key_prefix=mask_provider_key(raw_key),
        min_role=min_role,
        updated_by=admin_id,
    )
    dynamic_keys.set_env_key_min_role(provider, key_hash, min_role)
    return min_role


@router.post("/provider-keys/by-ref/disable", response_model=ProviderKeyByRefResponse)
async def disable_provider_key_by_ref(
    payload: ProviderKeyByRefRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> ProviderKeyByRefResponse:
    """Disable one provider key identified by the quota dashboard's ``key_ref``.

    Disables the credential at *every* source that holds it — each DB row plus
    the env copy — so a key configured twice cannot keep serving traffic from
    the source that was not toggled.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    _validate_provider(payload.provider)
    targets = await _resolve_key_ref(op_store, payload.provider, payload.key_ref)
    if targets.all_disabled:
        return ProviderKeyByRefResponse(
            provider=payload.provider,
            key_ref=payload.key_ref,
            source=targets.source,
            status="disabled",
            pools_updated=0,
        )

    pools_updated = 0
    # Tombstone the static/env copy first: the DB path deliberately keeps a raw
    # value in the pool while an active env key still shares it, so the env copy
    # has to stop counting as active before the DB rows are evicted.
    if targets.env_hash is not None and not targets.env_disabled and targets.raw_key is not None:
        pools_updated += await _tombstone_env_key(
            op_store, payload.provider, targets.raw_key, admin_id, actor
        )
    for key_id in targets.db_ids:
        db_result = await disable_provider_key(key_id, admin_id, actor, op_store)
        pools_updated += db_result.pools_updated

    return ProviderKeyByRefResponse(
        provider=payload.provider,
        key_ref=payload.key_ref,
        source=targets.source,
        status="disabled",
        pools_updated=pools_updated,
    )


@router.post("/provider-keys/by-ref/enable", response_model=ProviderKeyByRefResponse)
async def enable_provider_key_by_ref(
    payload: ProviderKeyByRefRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> ProviderKeyByRefResponse:
    """Re-enable one provider key identified by the quota dashboard's ``key_ref``.

    Clears the disabled state at every source holding the credential, so no
    stale tombstone or disabled row is left behind to strip the key from its
    pool at the next restart — or to render a second, disabled card for it.
    An env copy that was removed stays removed: a DB row with the same value is
    enabled on its own, at its own tier, and without one the call is refused.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    _validate_provider(payload.provider)
    targets = await _resolve_key_ref(op_store, payload.provider, payload.key_ref)
    if targets.all_active:
        return ProviderKeyByRefResponse(
            provider=payload.provider,
            key_ref=payload.key_ref,
            source=targets.source,
            status="active",
            pools_updated=0,
        )

    pools_updated = 0
    if targets.env_hash is not None and targets.env_disabled:
        if not await _is_removed_env_key(op_store, payload.provider, targets.env_hash):
            pools_updated += await _clear_env_tombstone(
                op_store, payload.provider, targets.env_hash, actor
            )
        elif targets.source == "env":
            raise HTTPException(409, _REMOVED_ENV_KEY)
    for key_id in targets.disabled_db_ids:
        db_result = await enable_provider_key(key_id, actor, op_store)
        pools_updated += db_result.pools_updated

    return ProviderKeyByRefResponse(
        provider=payload.provider,
        key_ref=payload.key_ref,
        source=targets.source,
        status="active",
        pools_updated=pools_updated,
    )


@router.post("/provider-keys/{key_id}/disable", response_model=SetProviderApiKeyStatusResponse)
async def disable_provider_key(
    key_id: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> SetProviderApiKeyStatusResponse:
    """Disable a DB-sourced provider key (reversible) and drop it from pools.

    An env copy of the key stays in service, reserved as this row was.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    target = await op_store.get_provider_key_full(key_id)
    if target is None:
        raise HTTPException(404, f"Provider key {key_id!r} not found")
    provider, raw_key = target

    env_copy_min_role = await _reserve_env_copy(op_store, provider, key_id, raw_key, admin_id)
    updated = await op_store.set_provider_key_status(key_id, "disabled")
    if not updated:
        raise HTTPException(404, f"Provider key {key_id!r} not found")

    # Don't evict the raw value from the pool if it is still active via another
    # source — another active DB row with the same value, or a non-disabled
    # env-configured key sharing it. (status was already flipped, so the active
    # full list no longer includes this row.)
    try:
        active_after = set(await op_store.list_provider_keys_full(provider))
    except Exception:
        active_after = set()
    shared = raw_key in active_after or dynamic_keys.is_active_env_static_key(provider, raw_key)
    pools_updated = 0 if shared else dynamic_keys.remove_key_from_pools(provider, raw_key)
    # The pool keeps one entry per raw value, so it still has this row's tier when
    # another source shares the value. Derive it again from the sources that are
    # left: an env copy has taken the reservation over by now.
    # Drop this row's tier declaration either way: a stale one would re-apply if the
    # same credential is added back later. Only report it when the value survives
    # through another source, where the resolved tier is what the pool now enforces.
    await _refresh_db_key_tiers(op_store, provider)
    reconciled_min_role = dynamic_keys.resolve_key_min_role(provider, raw_key) if shared else None

    await log_admin_action(
        op_store,
        action="disable_provider_key",
        actor=actor,
        target=AuditTarget("provider_key", key_id),
        details={
            "id": key_id,
            "provider": provider,
            "key_prefix": mask_provider_key(raw_key),
            "pools_updated": pools_updated,
            "reconciled_min_role": reconciled_min_role,
            "env_copy_min_role": env_copy_min_role,
        },
    )

    return SetProviderApiKeyStatusResponse(
        id=key_id,
        provider=provider,
        status="disabled",
        pools_updated=pools_updated,
    )


@router.post("/provider-keys/{key_id}/enable", response_model=SetProviderApiKeyStatusResponse)
async def enable_provider_key(
    key_id: str,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> SetProviderApiKeyStatusResponse:
    """Re-enable a disabled DB-sourced provider key and re-add it to pools."""
    if not op_store:
        raise HTTPException(500, "Database not configured")

    target = await op_store.get_provider_key_full(key_id)
    if target is None:
        raise HTTPException(404, f"Provider key {key_id!r} not found")
    provider, raw_key = target

    updated = await op_store.set_provider_key_status(key_id, "active")
    if not updated:
        raise HTTPException(404, f"Provider key {key_id!r} not found")

    # Re-enter at the tier the row was reserved for — re-enabling a pro-only key
    # must not quietly hand it back to every tier. The row counts as active again,
    # so refreshing before the attach is what makes its tier visible to the sweep.
    row_min_role = await op_store.get_provider_key_min_role(key_id)
    await _refresh_db_key_tiers(
        op_store,
        provider,
        fallback=(raw_key, row_min_role or "free"),
    )
    pools_updated = dynamic_keys.add_key_to_provider(provider, raw_key)
    if pools_updated == 0:
        logger.warning(
            "provider key %r re-enabled but attached to 0 pools for provider %r",
            key_id,
            provider,
        )

    await log_admin_action(
        op_store,
        action="enable_provider_key",
        actor=actor,
        target=AuditTarget("provider_key", key_id),
        details={
            "id": key_id,
            "provider": provider,
            "key_prefix": mask_provider_key(raw_key),
            "pools_updated": pools_updated,
        },
    )

    return SetProviderApiKeyStatusResponse(
        id=key_id,
        provider=provider,
        status="active",
        pools_updated=pools_updated,
    )


@router.post("/provider-keys/{key_id}/min-role", response_model=SetProviderApiKeyMinRoleResponse)
async def set_provider_key_min_role(
    request: Request,
    key_id: str,
    payload: SetProviderApiKeyMinRoleRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> SetProviderApiKeyMinRoleResponse:
    """Reserve a DB-sourced provider key for a tier (or release it back to all).

    ``min_role="free"`` un-reserves the key. Anything higher makes it invisible
    to callers below that role: they neither select it nor fall back to it, and a
    key reserved above every live user simply sits idle. Applied to the live
    pools immediately — no restart. Env-sourced keys go through
    ``POST /admin/provider-keys/min-role-env`` instead, since they are addressed
    by hash rather than by row id.

    Which roles a key serves decides whose traffic draws on it, so the
    signed-in administrator confirms the change (:func:`confirm_administrator`:
    a recent authenticator code, ``password`` or a fresh single sign-on);
    ``ADMIN_TOKEN`` cannot. An unknown key is refused first, so it spends no
    sign-in attempt.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    target = await op_store.get_provider_key_full(key_id)
    if target is None:
        raise HTTPException(404, f"Provider key {key_id!r} not found")
    provider, raw_key = target
    await confirm_administrator(
        request,
        op_store,
        payload.password,
        action=f"Changing which roles {provider} key {mask_provider_key(raw_key)} serves",
    )

    updated = await op_store.set_provider_key_min_role(key_id, payload.min_role)
    if not updated:
        raise HTTPException(404, f"Provider key {key_id!r} not found")

    enforced = await _refresh_db_key_tiers(
        op_store,
        provider,
        fallback=(raw_key, payload.min_role),
    )
    not_applied = enforced is not None and enforced != payload.min_role
    pools_updated = dynamic_keys.pools_holding_key(provider, raw_key)

    # The row is written either way, so the change is audited either way.
    await log_admin_action(
        op_store,
        action="set_provider_key_min_role",
        actor=actor,
        target=AuditTarget("provider_key", key_id),
        details={
            "id": key_id,
            "provider": provider,
            "key_prefix": mask_provider_key(raw_key),
            "min_role": payload.min_role,
            "pools_updated": 0 if not_applied else pools_updated,
            **({"enforced_min_role": enforced} if not_applied else {}),
        },
    )
    if not_applied:
        # The row is written, but the authoritative re-read failed and the fallback
        # refuses to relax a tier on a partial picture (another row may declare
        # something stricter for this same credential). Reporting success here would
        # tell the admin a key is released while the pool still excludes the tier
        # they just admitted — the one direction where silence has no safety
        # argument, since a tightening applies immediately and only a relaxation can
        # be left unapplied.
        raise HTTPException(
            status_code=503,
            detail=(
                f"Tier saved as {payload.min_role!r} but not applied: the live pools "
                f"still enforce {enforced!r} because the provider's declarations could "
                "not be re-read. The stored value is correct and takes effect on the "
                "next successful reconcile (any later key mutation, or a restart) — "
                "retry to apply it now."
            ),
        )

    return SetProviderApiKeyMinRoleResponse(
        id=key_id,
        provider=provider,
        min_role=payload.min_role,
        pools_updated=pools_updated,
    )


@router.delete("/provider-keys/{key_id}", response_model=DeleteProviderApiKeyResponse)
async def delete_provider_key(
    key_id: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> DeleteProviderApiKeyResponse:
    """Hard-delete a DB-sourced provider key and remove it from pools.

    An env copy of the key stays in service, reserved as this row was.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    target = await op_store.get_provider_key_full(key_id)
    if target is None:
        raise HTTPException(404, f"Provider key {key_id!r} not found")
    provider, raw_key = target

    try:
        # The deletion checks this again; asked first, a refusal changes no reservation.
        await nimbus_routes.refuse_pinned_key(op_store, key_id)
        env_copy_min_role = await _reserve_env_copy(op_store, provider, key_id, raw_key, admin_id)
        deleted = await op_store.delete_provider_key(key_id)
    except nimbus_routes.NimbusRouteConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, f"Provider key {key_id!r} not found")

    # ``remove_key_from_provider`` no-ops on a value that was never DB-injected,
    # but a value shared by *another* still-active source (a second DB row with
    # the same value, or a non-disabled env key) must also be preserved —
    # otherwise deleting one duplicate evicts the credential the other source
    # still relies on. The row is already hard-deleted, so the active full list
    # no longer includes it; if the value survives there or as an active env
    # static key, leave it in the pool. (Mirrors the disable handler's guard.)
    try:
        active_after = set(await op_store.list_provider_keys_full(provider))
    except Exception:
        active_after = set()
    shared = raw_key in active_after or dynamic_keys.is_active_env_static_key(provider, raw_key)
    # When shared, leave both the pool entry and the ``_db_injected_keys``
    # bookkeeping intact: the surviving source still owns the value, and a later
    # delete of *that* row re-runs this same guard. The tier is re-derived from
    # the surviving sources; an env copy has taken over this row's reservation.
    pools_updated = 0 if shared else dynamic_keys.remove_key_from_provider(provider, raw_key)
    # Drop this row's tier declaration either way: a stale one would re-apply if the
    # same credential is added back later. Only report it when the value survives
    # through another source, where the resolved tier is what the pool now enforces.
    await _refresh_db_key_tiers(op_store, provider)
    reconciled_min_role = dynamic_keys.resolve_key_min_role(provider, raw_key) if shared else None

    await log_admin_action(
        op_store,
        action="delete_provider_key",
        actor=actor,
        target=AuditTarget("provider_key", key_id),
        details={
            "id": key_id,
            "provider": provider,
            "key_prefix": mask_provider_key(raw_key),
            "pools_updated": pools_updated,
            "reconciled_min_role": reconciled_min_role,
            "env_copy_min_role": env_copy_min_role,
        },
    )

    return DeleteProviderApiKeyResponse(
        id=key_id,
        provider=provider,
        pools_updated=pools_updated,
    )
