"""Two-tier pre-dispatch security fence and persistent outbound attempt gate.

Separates two distinct runtime safety boundaries:

1. ``_TransitionBlock``: temporary fail-closed barrier engaged immediately upon
   observing a stricter model security configuration, before out-of-transaction
   DNS lookup, adapter build, or router startup begins. Cleared only when a
   validated bundle at the same ``epoch`` and ``model_revision >= target``
   publishes; retained (HTTP 503) if building fails, and never cleared by a
   discarded stale or cross-epoch build task.
2. ``_ModelSecurityPolicy`` / ``RoutingSecurityGate``: persistent security
   constraints enforced synchronously on **every** new outbound upstream
   attempt (including requests still holding an older ``PublishedModelBundle``
   across async auth, ``Nimbus`` local-decline cloud spillover, ``Fixed``
   fallback, ``RouteWise`` hedging/retries, and ``pin_provider``). Already
   dispatched streams continue to completion without interruption.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from routing.endpoints import route_id_for_adapter
from routing.prefill_load import estimate_prefill_tokens
from routing.routers import AllCircuitsOpenError, TargetUnavailableError
from serving.adapters.key_pool import KeyPoolEmpty
from serving.adapters.upstream_limiter import is_local_endpoint
from serving.config import nimbus_routes
from serving.config.settings import ROLE_RANK, VALID_ROLES
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from .seeding import CatalogModelSeed
    from .snapshot import RoutingModelSnapshot, SnapshotStamp

__all__ = [
    "RoutingSecurityGate",
    "stricter_role",
]


class _ModelPolicyBlockedError(AllCircuitsOpenError):
    """Refusal when a model-wide or cloud-tier security policy forbids dispatch.

    Subclasses ``AllCircuitsOpenError`` so every serving surface maps it to
    HTTP 503 without charging any endpoint circuit breaker or spinning futile
    sibling fallbacks.
    """

    uncharged_policy_refusal = True


class _EndpointPolicyBlockedError(TargetUnavailableError):
    """Refusal when a specific endpoint, route, or provider has been disabled.

    Subclasses ``TargetUnavailableError`` so unpinned routers may fall back to
    an enabled sibling endpoint while pinned dispatches fail closed with 503,
    never charging the never-contacted endpoint's circuit breaker.
    """

    uncharged_policy_refusal = True


@dataclass(frozen=True, slots=True)
class _TransitionBlock:
    """Temporary fail-closed fence held while a tighter model policy is building."""

    model_id: str
    epoch: str
    target_model_revision: int
    reason: str


@dataclass(frozen=True, slots=True)
class _ModelSecurityPolicy:
    """Latest enforced security boundary for one canonical model."""

    model_id: str
    epoch: str | None = None
    model_revision: int = 0
    required_role: str = "free"
    nimbus_active: bool = False
    cloud_max_input_tokens: int | None = None
    disabled_route_ids: frozenset[str] = frozenset()
    allowed_route_ids: frozenset[str] | None = None
    zero_weight_endpoint_ids: frozenset[str] = frozenset()
    retired: bool = False


def _role_rank(role: str | None) -> int:
    if not role:
        return 0
    return ROLE_RANK.get(role, 0)


def stricter_role(role_a: str, role_b: str) -> str:
    """Return the stricter of two role names according to ``ROLE_RANK``."""
    return role_a if _role_rank(role_a) >= _role_rank(role_b) else role_b


def _tighter_cap(cap_a: int | None, cap_b: int | None) -> int | None:
    if cap_a is None:
        return cap_b
    if cap_b is None:
        return cap_a
    return min(cap_a, cap_b)


def _cap_tightened(old_cap: int | None, new_cap: int | None) -> bool:
    if new_cap is None:
        return False
    if old_cap is None:
        return True
    return new_cap < old_cap


def _extract_policy_from_snapshot(
    snapshot: RoutingModelSnapshot,
    baseline_model: CatalogModelSeed | None = None,
) -> _ModelSecurityPolicy:
    """Derive the target ``_ModelSecurityPolicy`` represented by *snapshot*."""
    from .snapshot import model_required_role_setting_key, model_strategy_setting_key

    model_id = snapshot.model_id
    stored_role = snapshot.settings.get(model_required_role_setting_key(model_id))
    if snapshot.visibility_override is not None:
        required_role = (
            snapshot.visibility_override if snapshot.visibility_override in VALID_ROLES else "admin"
        )
    elif baseline_model is not None:
        required_role = getattr(baseline_model, "required_role", None) or "free"
    elif stored_role in VALID_ROLES:
        required_role = stored_role
    else:
        required_role = "free"

    raw_nimbus_setting = snapshot.settings.get(nimbus_routes.SETTING_KEY)
    try:
        nimbus_models = nimbus_routes.decode(raw_nimbus_setting)
    except ValueError:
        return _ModelSecurityPolicy(
            model_id=model_id,
            epoch=snapshot.stamp.epoch,
            model_revision=snapshot.stamp.model_revision,
            required_role="admin",
            nimbus_active=True,
            cloud_max_input_tokens=0,
            disabled_route_ids=frozenset(),
            retired=True,
        )

    baseline_strategy = (
        getattr(baseline_model, "configured_strategy", None) if baseline_model is not None else None
    )
    nimbus_entry = nimbus_models.get(model_id)
    if nimbus_entry and nimbus_entry.get("active"):
        nimbus_active = True
        raw_cap = nimbus_entry.get("cloud_max_input_tokens")
        cloud_cap = int(raw_cap) if raw_cap is not None else None
    elif (
        baseline_model is not None
        and baseline_strategy == "nimbus"
        and snapshot.settings.get(model_strategy_setting_key(model_id))
        not in ("fixed", "routewise")
    ):
        nimbus_active = True
        params = baseline_model.router_params or {}
        raw_cap = params.get("cloud_max_input_tokens")
        cloud_cap = int(raw_cap) if raw_cap is not None else None
    else:
        nimbus_active = False
        cloud_cap = None

    disabled_routes = frozenset(
        route_id
        for (owner, route_id), state in snapshot.route_states.items()
        if owner == model_id and (state.disabled or state.removed)
    )
    zero_weight_endpoints = frozenset(
        ep_id for ep_id, weight in snapshot.weight_overrides.items() if float(weight) <= 0.0
    )

    allowed_routes: set[str] = set()
    if baseline_model is not None:
        for r_seed in getattr(baseline_model, "routes", ()):
            rid = getattr(r_seed, "route_id", None)
            if isinstance(rid, str) and rid and rid not in disabled_routes:
                allowed_routes.add(rid)
    for cand in snapshot.candidates:
        cand_rid = str(cand.get("route_id") or "")
        cand_weight = float(cand.get("weight") or 0.0)
        if cand_rid and cand_rid not in disabled_routes and cand_weight > 0.0:
            allowed_routes.add(cand_rid)
    if nimbus_active and nimbus_entry:
        for engine in nimbus_entry.get("engines", ()):
            eng_rid = str(engine.get("route_id") or "")
            if (
                eng_rid
                and not engine.get("disabled", False)
                and float(engine.get("weight") or 0.0) > 0.0
            ):
                allowed_routes.add(eng_rid)

    is_runtime = baseline_model is None
    stored_strategy = snapshot.settings.get(model_strategy_setting_key(model_id))
    retired = bool(
        is_runtime
        and (
            not snapshot.candidates
            or stored_role not in VALID_ROLES
            or (stored_strategy not in ("fixed", "routewise") and not nimbus_active)
        )
    )

    return _ModelSecurityPolicy(
        model_id=model_id,
        epoch=snapshot.stamp.epoch,
        model_revision=snapshot.stamp.model_revision,
        required_role=required_role,
        nimbus_active=nimbus_active,
        cloud_max_input_tokens=cloud_cap,
        disabled_route_ids=disabled_routes,
        allowed_route_ids=frozenset() if retired else frozenset(allowed_routes),
        zero_weight_endpoint_ids=zero_weight_endpoints,
        retired=retired,
    )


_UNSET_API_KEY = object()
_ROLE_RANK_GET = ROLE_RANK.get


@dataclass(frozen=True, slots=True)
class _GateSnapshot:
    """Immutable point-in-time snapshot published atomically under ``_lock``."""

    published_policies: dict[str, _ModelSecurityPolicy]
    effective_policies: dict[str, _ModelSecurityPolicy]
    transition_blocks: dict[str, _TransitionBlock]
    alias_to_canonical: dict[str, str]
    known_canonicals: frozenset[str]
    retired_published: frozenset[str]
    has_any_retired_effective: bool
    disabled_providers: frozenset[str]


_EMPTY_SNAPSHOT = _GateSnapshot(
    published_policies={},
    effective_policies={},
    transition_blocks={},
    alias_to_canonical={},
    known_canonicals=frozenset(),
    retired_published=frozenset(),
    has_any_retired_effective=False,
    disabled_providers=frozenset(),
)


class RoutingSecurityGate:
    """In-memory two-tier security fence shared across all routers in a worker.

    All checks on the hot inference path are pure O(1) lock-free dictionary/set
    lookups against an atomically swapped immutable snapshot, with zero
    database queries and zero async or mutex lock waits.
    """

    def __init__(self) -> None:
        """Initialize empty security policy, alias, and local fence maps."""
        self._lock = threading.RLock()
        self._transition_blocks: dict[str, _TransitionBlock] = {}
        self._published_policies: dict[str, _ModelSecurityPolicy] = {}
        self._transient_policies: dict[str, _ModelSecurityPolicy] = {}
        self._alias_to_canonical: dict[str, str] = {}
        self._aliases_by_canonical: dict[str, set[str]] = {}
        self._disabled_providers: frozenset[str] = frozenset()
        self._provider_epoch: str | None = None
        self._provider_revision: int = 0
        self._local_provider_fence_seq: int = 0
        self._locally_fenced_disabled: dict[str, int] = {}
        self._local_role_fence_seq: int = 0
        self._locally_fenced_roles: dict[str, tuple[str, int]] = {}
        self._local_weight_fence_seq: int = 0
        self._locally_fenced_zero_weights: dict[str, dict[str, int]] = {}
        self._snapshot: _GateSnapshot = _EMPTY_SNAPSHOT

    def _publish_snapshot_locked(self) -> None:
        """Rebuild and atomically publish the lock-free read snapshot."""
        known: set[str] = set(self._published_policies)
        known.update(self._transient_policies)
        known.update(self._transition_blocks)
        known.update(self._locally_fenced_roles)
        known.update(self._locally_fenced_zero_weights)
        effective: dict[str, _ModelSecurityPolicy] = {}
        any_retired_eff = False
        for cid in known:
            policy = self._effective_policy_locked(cid)
            if policy is not None:
                effective[cid] = policy
                if policy.retired:
                    any_retired_eff = True
        retired_pub = frozenset(
            cid for cid, policy in self._published_policies.items() if policy.retired
        )
        self._snapshot = _GateSnapshot(
            published_policies=dict(self._published_policies),
            effective_policies=effective,
            transition_blocks=dict(self._transition_blocks),
            alias_to_canonical=dict(self._alias_to_canonical),
            known_canonicals=frozenset(known),
            retired_published=retired_pub,
            has_any_retired_effective=any_retired_eff,
            disabled_providers=self._disabled_providers,
        )

    def provider_fence_mark(self) -> int:
        """Return the current monotonic local provider-disable fence sequence."""
        with self._lock:
            return self._local_provider_fence_seq

    def role_fence_mark(self) -> int:
        """Return the current monotonic local visibility-tightening fence sequence."""
        with self._lock:
            return self._local_role_fence_seq

    def weight_fence_mark(self) -> int:
        """Return the current monotonic local zero-weight endpoint fence sequence."""
        with self._lock:
            return self._local_weight_fence_seq

    def observe_local_zero_weight_endpoint(self, model_id: str, endpoint_id: str) -> None:
        """Immediately enforce a committed or ambiguous zero-weight endpoint restriction."""
        with self._lock:
            canonical = self._resolve_canonical_locked(model_id)
            self._local_weight_fence_seq += 1
            self._locally_fenced_zero_weights.setdefault(canonical, {})[endpoint_id] = (
                self._local_weight_fence_seq
            )
            self._publish_snapshot_locked()

    def observe_local_role_tightening(self, model_id: str, required_role: str) -> None:
        """Immediately enforce a committed or ambiguous local visibility tightening."""
        role = required_role if required_role in VALID_ROLES else "admin"
        with self._lock:
            canonical = self._resolve_canonical_locked(model_id)
            self._local_role_fence_seq += 1
            prev = self._locally_fenced_roles.get(canonical)
            enforced = stricter_role(prev[0], role) if prev is not None else role
            self._locally_fenced_roles[canonical] = (enforced, self._local_role_fence_seq)
            self._publish_snapshot_locked()

    def _resolve_canonical_locked(self, model_id: str, adapter: Any | None = None) -> str:
        if (
            model_id in self._published_policies
            or model_id in self._transient_policies
            or model_id in self._transition_blocks
            or model_id in self._locally_fenced_roles
            or model_id in self._locally_fenced_zero_weights
        ):
            return model_id
        mapped = self._alias_to_canonical.get(model_id)
        if mapped is not None:
            return mapped
        if adapter is not None:
            cfg_id = getattr(getattr(adapter, "config", None), "id", None)
            if isinstance(cfg_id, str) and cfg_id:
                if (
                    cfg_id in self._published_policies
                    or cfg_id in self._transient_policies
                    or cfg_id in self._transition_blocks
                    or cfg_id in self._locally_fenced_roles
                    or cfg_id in self._locally_fenced_zero_weights
                ):
                    return cfg_id
                return self._alias_to_canonical.get(cfg_id, cfg_id)
        return model_id

    def _can_register_alias_locked(self, canonical_model_id: str, alias: str) -> bool:
        if not alias or alias == canonical_model_id:
            return False
        if alias in self._published_policies or alias in self._transient_policies:
            return False
        existing_owner = self._alias_to_canonical.get(alias)
        if existing_owner is not None and existing_owner != canonical_model_id:
            owner_policy = self._published_policies.get(existing_owner)
            if owner_policy is not None and owner_policy.retired:
                return False
        return True

    def alias_owner(self, alias: str) -> str | None:
        """Return the canonical model currently owning *alias* in this gate, if any."""
        return self._snapshot.alias_to_canonical.get(alias)

    def can_register_alias(self, canonical_model_id: str, alias: str) -> bool:
        """Return whether *alias* may be bound to *canonical_model_id* without clobbering."""
        with self._lock:
            return self._can_register_alias_locked(canonical_model_id, alias)

    def replace_aliases(self, canonical_model_id: str, aliases: Sequence[str]) -> None:
        """Replace *canonical_model_id*'s owned aliases while protecting canonical/retired ids."""
        with self._lock:
            self._replace_aliases_locked(canonical_model_id, aliases)
            self._publish_snapshot_locked()

    def _replace_aliases_locked(self, canonical_model_id: str, aliases: Sequence[str]) -> None:
        self._alias_to_canonical.pop(canonical_model_id, None)
        for owner, owner_aliases in self._aliases_by_canonical.items():
            if owner != canonical_model_id:
                owner_aliases.discard(canonical_model_id)
        prev_aliases = self._aliases_by_canonical.pop(canonical_model_id, set())
        for old_alias in prev_aliases:
            if self._alias_to_canonical.get(old_alias) == canonical_model_id:
                self._alias_to_canonical.pop(old_alias, None)
        new_set: set[str] = set()
        for alias in aliases:
            if self._can_register_alias_locked(canonical_model_id, alias):
                prev_owner = self._alias_to_canonical.get(alias)
                if prev_owner is not None and prev_owner != canonical_model_id:
                    prev_set = self._aliases_by_canonical.get(prev_owner)
                    if prev_set is not None:
                        prev_set.discard(alias)
                self._alias_to_canonical[alias] = canonical_model_id
                new_set.add(alias)
        if new_set:
            self._aliases_by_canonical[canonical_model_id] = new_set

    def _effective_policy_locked(self, canonical_id: str) -> _ModelSecurityPolicy | None:
        base = self._transient_policies.get(canonical_id) or self._published_policies.get(
            canonical_id
        )
        fenced = self._locally_fenced_roles.get(canonical_id)
        if fenced is not None:
            fenced_role, _ = fenced
            if base is None:
                base = _ModelSecurityPolicy(model_id=canonical_id, required_role=fenced_role)
            elif _role_rank(fenced_role) > _role_rank(base.required_role):
                base = replace(base, required_role=fenced_role)
        fenced_zero = self._locally_fenced_zero_weights.get(canonical_id)
        if fenced_zero:
            zero_set = frozenset(fenced_zero)
            if base is None:
                base = _ModelSecurityPolicy(
                    model_id=canonical_id,
                    zero_weight_endpoint_ids=zero_set,
                )
            elif not zero_set.issubset(base.zero_weight_endpoint_ids):
                base = replace(
                    base,
                    zero_weight_endpoint_ids=base.zero_weight_endpoint_ids | zero_set,
                )
        return base

    def register_aliases(self, canonical_model_id: str, aliases: Sequence[str]) -> None:
        """Register alias -> canonical mappings so alias dispatches hit canonical fences."""
        with self._lock:
            self._alias_to_canonical.pop(canonical_model_id, None)
            owned = self._aliases_by_canonical.setdefault(canonical_model_id, set())
            for alias in aliases:
                if self._can_register_alias_locked(canonical_model_id, alias):
                    prev_owner = self._alias_to_canonical.get(alias)
                    if prev_owner is not None and prev_owner != canonical_model_id:
                        prev_set = self._aliases_by_canonical.get(prev_owner)
                        if prev_set is not None:
                            prev_set.discard(alias)
                    self._alias_to_canonical[alias] = canonical_model_id
                    owned.add(alias)
            self._publish_snapshot_locked()

    def transition_block_for(self, model_id: str) -> _TransitionBlock | None:
        """Return the active transition block for *model_id* (or its alias), if any."""
        snap = self._snapshot
        blocks = snap.transition_blocks
        if not blocks:
            return None
        canonical = (
            model_id
            if model_id in snap.known_canonicals
            else snap.alias_to_canonical.get(model_id, model_id)
        )
        return blocks.get(canonical)

    def policy_for(self, model_id: str) -> _ModelSecurityPolicy | None:
        """Return the active security policy for *model_id* (or its alias), if any."""
        snap = self._snapshot
        canonical = (
            model_id
            if model_id in snap.known_canonicals
            else snap.alias_to_canonical.get(model_id, model_id)
        )
        return snap.effective_policies.get(canonical)

    def has_stored_policy(self, model_id: str) -> bool:
        """Return whether *model_id* published what the store holds, not only its catalog seed."""
        snap = self._snapshot
        canonical = (
            model_id
            if model_id in snap.known_canonicals
            else snap.alias_to_canonical.get(model_id, model_id)
        )
        policy = snap.published_policies.get(canonical)
        return policy is not None and policy.epoch is not None

    @property
    def disabled_providers(self) -> frozenset[str]:
        """Return the currently enforced disabled provider set."""
        return self._snapshot.disabled_providers

    def seed_baseline_model(
        self,
        model_id: str,
        *,
        aliases: Sequence[str] = (),
        required_role: str = "free",
        nimbus_active: bool = False,
        cloud_max_input_tokens: int | None = None,
        disabled_route_ids: frozenset[str] = frozenset(),
        allowed_route_ids: frozenset[str] | None = None,
    ) -> None:
        """Seed initial catalog security policy at cold start before DB sync."""
        with self._lock:
            self._replace_aliases_locked(model_id, aliases)
            self._published_policies[model_id] = _ModelSecurityPolicy(
                model_id=model_id,
                epoch=None,
                model_revision=0,
                required_role=required_role,
                nimbus_active=nimbus_active,
                cloud_max_input_tokens=cloud_max_input_tokens,
                disabled_route_ids=frozenset(disabled_route_ids),
                allowed_route_ids=(
                    frozenset(allowed_route_ids) if allowed_route_ids is not None else None
                ),
                retired=False,
            )
            self._publish_snapshot_locked()

    def mark_model_retired(
        self,
        model_id: str,
        *,
        aliases: Sequence[str] = (),
    ) -> None:
        """Enforce persistent retirement for *model_id* so older leases cannot start attempts."""
        with self._lock:
            canonical = self._resolve_canonical_locked(model_id)
            owned = self._aliases_by_canonical.setdefault(canonical, set())
            for alias in aliases:
                current_owner = self._alias_to_canonical.get(alias)
                owner_policy = (
                    self._published_policies.get(current_owner)
                    if current_owner is not None
                    else None
                )
                if (
                    current_owner is not None
                    and current_owner != canonical
                    and not (owner_policy is not None and owner_policy.retired)
                ):
                    owned.discard(alias)
                    continue
                if (
                    alias
                    and alias != canonical
                    and alias not in self._published_policies
                    and alias not in self._transient_policies
                ):
                    if current_owner is not None and current_owner != canonical:
                        prev_set = self._aliases_by_canonical.get(current_owner)
                        if prev_set is not None:
                            prev_set.discard(alias)
                    self._alias_to_canonical[alias] = canonical
                    owned.add(alias)
            prior = self._published_policies.get(canonical)
            self._published_policies[canonical] = _ModelSecurityPolicy(
                model_id=canonical,
                epoch=prior.epoch if prior else None,
                model_revision=prior.model_revision if prior else 0,
                required_role=prior.required_role if prior else "admin",
                nimbus_active=prior.nimbus_active if prior else False,
                cloud_max_input_tokens=prior.cloud_max_input_tokens if prior else None,
                disabled_route_ids=prior.disabled_route_ids if prior else frozenset(),
                allowed_route_ids=frozenset(),
                zero_weight_endpoint_ids=prior.zero_weight_endpoint_ids if prior else frozenset(),
                retired=True,
            )
            self._transient_policies.pop(canonical, None)
            self._transition_blocks.pop(canonical, None)
            self._locally_fenced_roles.pop(canonical, None)
            self._locally_fenced_zero_weights.pop(canonical, None)
            self._publish_snapshot_locked()

    def is_model_retired(self, model_id: str) -> bool:
        """Return True when *model_id* is tombstoned as retired."""
        snap = self._snapshot
        retired = snap.retired_published
        if not retired:
            return False
        canonical = (
            model_id
            if model_id in snap.known_canonicals
            else snap.alias_to_canonical.get(model_id, model_id)
        )
        return canonical in retired

    def is_canonical_model_retired(self, canonical_model_id: str) -> bool:
        """Return True only when *canonical_model_id* itself is tombstoned as retired."""
        return canonical_model_id in self._snapshot.retired_published

    def clear_retirement_on_publish(
        self,
        model_id: str,
        *,
        stamp: SnapshotStamp | None = None,
        aliases: Sequence[str] = (),
        required_role: str = "free",
        allowed_route_ids: frozenset[str] | None = None,
        disabled_route_ids: frozenset[str] = frozenset(),
    ) -> None:
        """Clear a retired tombstone for *model_id* when *model_id* itself publishes again."""
        with self._lock:
            prior = self._published_policies.get(model_id)
            if prior is None or not prior.retired:
                return
            if (
                prior.epoch is not None
                and stamp is not None
                and stamp.epoch != "boot"
                and stamp.epoch == prior.epoch
                and stamp.model_revision < prior.model_revision
            ):
                return
            has_versioned_stamp = stamp is not None and stamp.epoch != "boot"
            self._published_policies[model_id] = replace(
                prior,
                epoch=stamp.epoch if has_versioned_stamp else prior.epoch,
                model_revision=stamp.model_revision
                if has_versioned_stamp
                else prior.model_revision,
                required_role=required_role,
                allowed_route_ids=allowed_route_ids,
                disabled_route_ids=(
                    disabled_route_ids
                    if allowed_route_ids is not None
                    else prior.disabled_route_ids
                ),
                retired=False,
            )
            transient = self._transient_policies.get(model_id)
            if (
                transient is not None
                and transient.retired
                and (
                    transient.epoch is None
                    or stamp is None
                    or stamp.epoch != transient.epoch
                    or stamp.model_revision >= transient.model_revision
                )
            ):
                self._transient_policies[model_id] = replace(transient, retired=False)
            self._replace_aliases_locked(model_id, aliases)
            self._publish_snapshot_locked()

    def observe_disabled_providers(
        self,
        disabled_providers: frozenset[str],
        *,
        epoch: str | None = None,
        provider_revision: int = 0,
        local_fence: bool = False,
    ) -> None:
        """Immediately enforce newly observed disabled providers before builds finish."""
        with self._lock:
            if (
                epoch is not None
                and self._provider_epoch == epoch
                and provider_revision < self._provider_revision
            ):
                return
            added = frozenset(disabled_providers)
            if local_fence and added:
                self._local_provider_fence_seq += 1
                seq = self._local_provider_fence_seq
                for prov in added:
                    self._locally_fenced_disabled[prov] = seq
            self._disabled_providers = self._disabled_providers | added
            if epoch is not None and (
                self._provider_epoch != epoch or provider_revision > self._provider_revision
            ):
                self._provider_epoch = epoch
                self._provider_revision = provider_revision
            self._publish_snapshot_locked()

    def _commit_disabled_providers_locked(
        self,
        disabled_providers: frozenset[str],
        *,
        epoch: str | None = None,
        provider_revision: int = 0,
        read_fence_mark: int | None = None,
    ) -> bool:
        """Apply authoritative disabled providers under ``self._lock``; return True if updated."""
        if epoch is None and self._provider_epoch is not None:
            return False
        if (
            epoch is not None
            and self._provider_epoch == epoch
            and provider_revision < self._provider_revision
        ):
            return False
        committed = set(disabled_providers)
        if self._locally_fenced_disabled:
            if read_fence_mark is None:
                committed.update(self._locally_fenced_disabled.keys())
            else:
                for prov, fenced_seq in list(self._locally_fenced_disabled.items()):
                    if read_fence_mark < fenced_seq:
                        committed.add(prov)
                    elif prov not in committed:
                        self._locally_fenced_disabled.pop(prov, None)
        self._disabled_providers = frozenset(committed)
        if epoch is not None:
            self._provider_epoch = epoch
            self._provider_revision = provider_revision
        return True

    def commit_disabled_providers(
        self,
        disabled_providers: frozenset[str],
        *,
        epoch: str | None = None,
        provider_revision: int = 0,
        read_fence_mark: int | None = None,
    ) -> None:
        """Commit the authoritative disabled provider set (allowing re-enables) on publish."""
        with self._lock:
            if self._commit_disabled_providers_locked(
                disabled_providers,
                epoch=epoch,
                provider_revision=provider_revision,
                read_fence_mark=read_fence_mark,
            ):
                self._publish_snapshot_locked()

    def observe_snapshot(
        self,
        snapshot: RoutingModelSnapshot,
        baseline_model: CatalogModelSeed | None = None,
    ) -> _ModelSecurityPolicy:
        """Install transient strictest constraints during build and return the true target policy."""
        target = _extract_policy_from_snapshot(snapshot, baseline_model)
        if baseline_model is not None:
            self.register_aliases(snapshot.model_id, getattr(baseline_model, "aliases", ()))
        self.observe_disabled_providers(
            snapshot.disabled_providers,
            epoch=snapshot.stamp.epoch,
            provider_revision=snapshot.stamp.provider_revision,
        )
        with self._lock:
            if not target.retired:
                old_owner = self._alias_to_canonical.pop(snapshot.model_id, None)
                if old_owner is not None and old_owner in self._aliases_by_canonical:
                    self._aliases_by_canonical[old_owner].discard(snapshot.model_id)
            current = self._effective_policy_locked(snapshot.model_id)
            if (
                current is not None
                and current.epoch == snapshot.stamp.epoch
                and snapshot.stamp.model_revision < current.model_revision
            ):
                self._publish_snapshot_locked()
                return target

            published = self._published_policies.get(snapshot.model_id)
            base = current if current is not None else published
            if base is None:
                tightened_nimbus = target.nimbus_active
                tightened_role = _role_rank(target.required_role) > 0
                tightened_retired = False
                merged = target
            else:
                tightened_role = _role_rank(target.required_role) > _role_rank(base.required_role)
                tightened_nimbus = (target.nimbus_active and not base.nimbus_active) or (
                    target.nimbus_active
                    and base.nimbus_active
                    and _cap_tightened(base.cloud_max_input_tokens, target.cloud_max_input_tokens)
                )
                tightened_retired = target.retired and not base.retired
                merged_nimbus = base.nimbus_active or target.nimbus_active
                merged_cap = (
                    _tighter_cap(
                        base.cloud_max_input_tokens if base.nimbus_active else None,
                        target.cloud_max_input_tokens if target.nimbus_active else None,
                    )
                    if merged_nimbus
                    else None
                )
                if base.allowed_route_ids is not None and target.allowed_route_ids is not None:
                    merged_allowed: frozenset[str] | None = (
                        base.allowed_route_ids & target.allowed_route_ids
                    )
                else:
                    merged_allowed = (
                        target.allowed_route_ids
                        if target.allowed_route_ids is not None
                        else base.allowed_route_ids
                    )
                merged = _ModelSecurityPolicy(
                    model_id=snapshot.model_id,
                    epoch=snapshot.stamp.epoch,
                    model_revision=snapshot.stamp.model_revision,
                    required_role=stricter_role(base.required_role, target.required_role),
                    nimbus_active=merged_nimbus,
                    cloud_max_input_tokens=merged_cap,
                    disabled_route_ids=base.disabled_route_ids | target.disabled_route_ids,
                    allowed_route_ids=merged_allowed,
                    zero_weight_endpoint_ids=(
                        base.zero_weight_endpoint_ids | target.zero_weight_endpoint_ids
                    ),
                    retired=base.retired or target.retired,
                )

            self._transient_policies[snapshot.model_id] = merged

            if base is not None and (tightened_role or tightened_nimbus or tightened_retired):
                existing_block = self._transition_blocks.get(snapshot.model_id)
                if (
                    existing_block is None
                    or existing_block.epoch != snapshot.stamp.epoch
                    or snapshot.stamp.model_revision >= existing_block.target_model_revision
                ):
                    reason = (
                        "Waiting for the Nimbus policy"
                        if tightened_nimbus
                        else "Waiting for tightened model access policy"
                    )
                    self._transition_blocks[snapshot.model_id] = _TransitionBlock(
                        model_id=snapshot.model_id,
                        epoch=snapshot.stamp.epoch,
                        target_model_revision=snapshot.stamp.model_revision,
                        reason=reason,
                    )
            self._publish_snapshot_locked()
            return target

    def install_startup_fence(
        self,
        model_ids: Sequence[str],
        *,
        reason: str = "Initial routing policy could not be established; waiting for reconciliation",
    ) -> None:
        """Fail-close *model_ids* at cold start until authoritative DB policy publishes."""
        with self._lock:
            for mid in model_ids:
                canonical = self._resolve_canonical_locked(mid)
                if canonical not in self._transition_blocks:
                    self._transition_blocks[canonical] = _TransitionBlock(
                        model_id=canonical,
                        epoch="__startup__",
                        target_model_revision=0,
                        reason=reason,
                    )
            self._publish_snapshot_locked()

    def commit_published(
        self,
        policy: _ModelSecurityPolicy,
        stamp: SnapshotStamp,
        *,
        aliases: Sequence[str] = (),
        disabled_providers: frozenset[str] | None = None,
        read_fence_mark: int | None = None,
        read_role_fence_mark: int | None = None,
        read_weight_fence_mark: int | None = None,
    ) -> None:
        """Publish the validated *policy* at *stamp* and lift satisfied transient fences."""
        with self._lock:
            canonical = policy.model_id
            current_pub = self._published_policies.get(canonical)
            if (
                current_pub is not None
                and current_pub.epoch == stamp.epoch
                and stamp.model_revision < current_pub.model_revision
            ):
                return
            if not policy.retired:
                self._replace_aliases_locked(canonical, aliases)
            self._published_policies[canonical] = _ModelSecurityPolicy(
                model_id=canonical,
                epoch=stamp.epoch,
                model_revision=stamp.model_revision,
                required_role=policy.required_role,
                nimbus_active=policy.nimbus_active,
                cloud_max_input_tokens=policy.cloud_max_input_tokens,
                disabled_route_ids=policy.disabled_route_ids,
                allowed_route_ids=policy.allowed_route_ids,
                zero_weight_endpoint_ids=policy.zero_weight_endpoint_ids,
                retired=policy.retired,
            )
            fenced_role_entry = self._locally_fenced_roles.get(canonical)
            if (
                fenced_role_entry is not None
                and read_role_fence_mark is not None
                and read_role_fence_mark >= fenced_role_entry[1]
            ):
                del self._locally_fenced_roles[canonical]
            fenced_zero_entries = self._locally_fenced_zero_weights.get(canonical)
            if fenced_zero_entries is not None and read_weight_fence_mark is not None:
                for ep_id, seq in list(fenced_zero_entries.items()):
                    if read_weight_fence_mark >= seq:
                        del fenced_zero_entries[ep_id]
                if not fenced_zero_entries:
                    del self._locally_fenced_zero_weights[canonical]
            transient = self._transient_policies.get(canonical)
            if transient is not None and (
                transient.epoch != stamp.epoch or stamp.model_revision >= transient.model_revision
            ):
                del self._transient_policies[canonical]
            block = self._transition_blocks.get(canonical)
            if block is not None and (
                block.epoch != stamp.epoch or stamp.model_revision >= block.target_model_revision
            ):
                del self._transition_blocks[canonical]
            if disabled_providers is not None:
                self._commit_disabled_providers_locked(
                    disabled_providers,
                    epoch=stamp.epoch,
                    provider_revision=stamp.provider_revision,
                    read_fence_mark=read_fence_mark,
                )
            self._publish_snapshot_locked()

    def check_model_entry(
        self,
        model_id: str,
        *,
        caller_role: str | None = None,
        model_role_exempt: bool = False,
    ) -> None:
        """Verify model-level transition and persistent access gates before dispatch."""
        snap = self._snapshot
        canonical = (
            model_id
            if model_id in snap.known_canonicals
            else snap.alias_to_canonical.get(model_id, model_id)
        )
        block = snap.transition_blocks.get(canonical) if snap.transition_blocks else None
        if block is not None:
            raise _ModelPolicyBlockedError(f"{block.reason} for model {canonical}")
        policy = snap.effective_policies.get(canonical)
        if policy is not None:
            if policy.retired:
                raise _ModelPolicyBlockedError(f"Model {canonical} has been retired")
            if (
                not model_role_exempt
                and policy.required_role != "free"
                and caller_role is not None
                and _ROLE_RANK_GET(caller_role, 0) < _ROLE_RANK_GET(policy.required_role, 0)
            ):
                raise _ModelPolicyBlockedError(
                    f"Model {canonical} now requires role {policy.required_role}"
                )

    def check_attempt(
        self,
        *,
        model_id: str,
        endpoint_id: str,
        adapter: Any,
        messages: Sequence[Mapping[str, Any]] | None = None,
        params: Mapping[str, Any] | None = None,
        caller_role: str | None = None,
        model_role_exempt: bool = False,
        selected_api_key: Any = _UNSET_API_KEY,
        at_send_time: bool = False,
    ) -> None:
        """Enforce all active security policies right before opening an upstream call."""
        snap = self._snapshot
        cfg = getattr(adapter, "config", None)
        known = snap.known_canonicals
        if model_id in known:
            canonical = model_id
        else:
            mapped = snap.alias_to_canonical.get(model_id)
            if mapped is not None:
                canonical = mapped
            else:
                cfg_id_hint = getattr(cfg, "id", None) if cfg is not None else None
                if isinstance(cfg_id_hint, str) and cfg_id_hint:
                    canonical = (
                        cfg_id_hint
                        if cfg_id_hint in known
                        else snap.alias_to_canonical.get(cfg_id_hint, cfg_id_hint)
                    )
                else:
                    canonical = model_id

        if snap.has_any_retired_effective and cfg is not None:
            cfg_id = getattr(cfg, "id", None)
            if isinstance(cfg_id, str) and cfg_id:
                adapter_canonical = (
                    cfg_id if cfg_id in known else snap.alias_to_canonical.get(cfg_id, cfg_id)
                )
                if adapter_canonical != canonical:
                    adapter_policy = snap.effective_policies.get(adapter_canonical)
                    if adapter_policy is not None and adapter_policy.retired:
                        raise _ModelPolicyBlockedError(
                            f"Model {adapter_canonical} has been retired"
                        )

        if snap.transition_blocks:
            block = snap.transition_blocks.get(canonical)
            if block is not None:
                raise _ModelPolicyBlockedError(f"{block.reason} for model {canonical}")

        policy = snap.effective_policies.get(canonical)
        key_pool = getattr(adapter, "_key_pool", None)
        need_role = key_pool is not None or (
            policy is not None and not model_role_exempt and policy.required_role != "free"
        )
        effective_role = caller_role
        if effective_role is None and need_role:
            ctx = req_ctx.get()
            if ctx:
                raw_role = ctx.get(req_ctx.USER_ROLE) or ctx.get("caller_role")
                if isinstance(raw_role, str) and raw_role:
                    effective_role = raw_role

        if policy is not None:
            if policy.retired:
                raise _ModelPolicyBlockedError(f"Model {canonical} has been retired")
            if (
                not model_role_exempt
                and policy.required_role != "free"
                and effective_role is not None
                and _ROLE_RANK_GET(effective_role, 0) < _ROLE_RANK_GET(policy.required_role, 0)
            ):
                raise _ModelPolicyBlockedError(
                    f"Model {canonical} now requires role {policy.required_role}"
                )

        # The label the route carries, as everywhere else: a route labelled apart from the
        # provider it talks to has a switch of its own.
        disabled_providers = snap.disabled_providers
        if disabled_providers and getattr(cfg, "provider", None) in disabled_providers:
            raise _EndpointPolicyBlockedError(f"Provider for endpoint {endpoint_id} is disabled")

        if policy is not None:
            if policy.disabled_route_ids or policy.allowed_route_ids is not None:
                route_id = route_id_for_adapter(adapter)
                if policy.disabled_route_ids and route_id in policy.disabled_route_ids:
                    raise _EndpointPolicyBlockedError(
                        f"Route {route_id} for model {canonical} is disabled"
                    )
                if (
                    policy.allowed_route_ids is not None
                    and route_id
                    and route_id not in policy.allowed_route_ids
                ):
                    raise _EndpointPolicyBlockedError(
                        f"Route {route_id} for model {canonical} has been removed or deactivated"
                    )
            if policy.zero_weight_endpoint_ids and endpoint_id in policy.zero_weight_endpoint_ids:
                raise _EndpointPolicyBlockedError(
                    f"Endpoint {endpoint_id} for model {canonical} has zero routing weight"
                )

        if key_pool is not None:
            is_send_check = at_send_time or (selected_api_key is not _UNSET_API_KEY)
            if is_send_check:
                if (
                    selected_api_key is None
                    or selected_api_key is _UNSET_API_KEY
                    or not str(selected_api_key).strip()
                ):
                    raise _EndpointPolicyBlockedError(
                        f"Anonymous dispatch for endpoint {endpoint_id} is not permitted once credentials are required"
                    )
                usable_now = getattr(key_pool, "is_key_usable_now", None)
                if callable(usable_now) and not usable_now(selected_api_key, role=effective_role):
                    raise _EndpointPolicyBlockedError(
                        f"Selected credential for endpoint {endpoint_id} was revoked or restricted"
                    )
            has_cap = getattr(adapter, "has_capacity_for_role", None)
            if callable(has_cap) and not has_cap(effective_role) and not key_pool.snapshot_keys():
                provider_label = (
                    getattr(key_pool, "_provider_label", None)
                    or getattr(cfg, "provider", None)
                    or endpoint_id
                )
                empty_exc = KeyPoolEmpty.for_provider(str(provider_label))
                empty_exc.uncharged_policy_refusal = True  # type: ignore[attr-defined]
                try:
                    raise empty_exc
                finally:
                    # The local would keep the request too (see ``serving.http.tries``).
                    del empty_exc

        if policy is not None and policy.nimbus_active:
            admission = getattr(cfg, "admission", None)
            self_hosted = is_local_endpoint(
                getattr(cfg, "base_url", None),
                deployment_type=getattr(cfg, "deployment_type", "auto"),
            )
            if self_hosted and admission != "nimbus":
                raise _ModelPolicyBlockedError(
                    f"Self-hosted endpoint {endpoint_id} lacks Nimbus admission for model {canonical}"
                )
            if admission != "nimbus" and policy.cloud_max_input_tokens is not None:
                tools = params.get("tools") if isinstance(params, Mapping) else None
                response_format = (
                    params.get("response_format") if isinstance(params, Mapping) else None
                )
                estimated_tokens = None
                if isinstance(params, Mapping):
                    raw_est = params.get("_estimated_input_tokens")
                    if isinstance(raw_est, int) and raw_est >= 0:
                        estimated_tokens = raw_est
                if estimated_tokens is None:
                    estimated_tokens = estimate_prefill_tokens(
                        list(messages or ()),
                        tools=tools if isinstance(tools, list) else None,
                        response_format=response_format,
                    )
                if estimated_tokens > policy.cloud_max_input_tokens:
                    raise _ModelPolicyBlockedError(
                        f"Prompt of {estimated_tokens} estimated tokens exceeds "
                        f"cloud_max_input_tokens ({policy.cloud_max_input_tokens}) "
                        f"for model {canonical}"
                    )
