"""Multi-key API rotation with sequential (use-one-until-it-errors) selection.

Each adapter that opts into multi-key holds a KeyPool. The pool exposes
``acquire(affinity_key)`` and ``release(lease, outcome)``. State is
in-process, behind a single ``threading.Lock``.

Selection is **sequential**: the pool always hands out the earliest usable
key and only advances to a later key once an earlier one is muted or has
already been tried by this request. Upstream failures that are key-specific
or transient — rate limit/quota (429), auth/permission (401/402/403),
request-timeout / too-early (408/425), any 5xx, and non-HTTP failures such as
timeouts and connection errors — move the request onto another key.
Request-scoped client errors (other 4xx like 400/404/422) do *not*: they fail
identically on every key, so rotating would burn the whole pool on one bad
request. The net effect is "use one key until it runs out of quota or errors,
then move to the next".

**Rotation comes before muting.** A failure only mutes the key when the caller
has nowhere left to rotate to — every other key this caller may use is muted,
removed, or already tried in this request. While an untried usable key
remains, ``release`` reports ``ROTATED``: the request moves on and the failing
key stays selectable, so a one-off blip never costs a key its place in the
pool. The trade is deliberate: a persistently dead key (revoked credential,
exhausted quota) is re-tried by each request that has not yet rotated past it,
one wasted upstream round trip each, until the last-resort path finally mutes
it. Rotation repoints the caller's affinity binding onto the key that worked,
so a repeat caller pays that round trip once rather than every request.

Once there *is* nothing to rotate to, the key is muted for ``MUTE_SECONDS``
(20 seconds) — long enough to move traffic off a key that is failing right
now, short enough that a recovered key is back in service almost immediately.

Key-specific failures (429/401/402/403) mute even the *last* usable key, since
retrying that key immediately cannot succeed. But for a pool with only one key
usable, that means every rate-limit blip costs a total blackout with nothing to
rotate to. To keep that blip-tolerant without giving up the safety net for a
genuinely dead/exhausted key, the sole remaining key instead gets a couple of
free passes (``SOLE_KEY_BACKOFF_THRESHOLD``) before it starts muting, then
backs off from ``SOLE_KEY_BACKOFF_BASE_SECONDS`` up to the ``MUTE_SECONDS``
ceiling as a sustained failure streak continues.

**A refusal may be about the request.** Providers answer 402 and 403 for a bad
key or account, and also for a single request they will not serve, whichever key
carries it. So while a single caller has met them since the key last served
anyone, they count, and mute the key, for that caller alone. From the second
caller on they count for everyone.

**Tier reservation.** Each key carries a ``min_role`` (default ``"free"`` — no
reservation). A caller whose role does not meet a key's ``min_role`` never sees
that key: it is filtered out of ``acquire``, out ``size``, and out of the
sole-key bookkeeping in ``release``. Among the keys a caller *can* use,
reserved keys are preferred over shared ones (highest ``min_role`` first, then
configuration order), so an entitled caller drains the capacity set aside for
it before touching the pool every tier shares. ``role=None`` means an
unrestricted internal caller (health probes, warmups) and sees every key.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING, TypeVar

from serving.config.settings import ROLE_RANK, has_role

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

T = TypeVar("T")

# 4xx statuses that are key-specific (not request-scoped) and so should rotate
# the request onto another key — and mute this one once there is none left:
# auth/permission, payment, request-timeout/too-early, and rate limit/quota. All
# other 4xx are treated as request-scoped.
_MUTABLE_4XX = frozenset({401, 402, 403, 408, 425, 429})

# The subset of mutable statuses where the *key itself* is the problem — quota
# exhausted (429) or auth/payment rejected (401/402/403). These mute the key
# even when it is the only usable one, since retrying the same key cannot
# succeed. Every other mutable status (408/425, 5xx, network sentinel 0) is
# transient / provider-side: muting the sole remaining key on a blip would take
# the route offline for no reason, so the last usable key is kept for those.
_KEY_SPECIFIC_STATUSES = frozenset({401, 402, 403, 429})

# The key-specific statuses that a provider also gives a single request: 403 for
# a prompt its moderation refuses, 402 for an output limit that the remaining
# credit does not cover. From one caller they do not tell which of the two it is
# (see ``_Refusals``).
_MAYBE_REQUEST_STATUSES = frozenset({402, 403})


def should_mute_status(status_code: int) -> bool:
    """Whether an upstream outcome should move the request off this key.

    True for failures that are key-specific or transient: rate limit/quota
    (429), auth/permission (401/402/403), request-timeout / too-early
    (408/425), any 5xx, and non-HTTP failures (``status_code == 0`` for
    timeouts / connection errors). Those rotate to another key, and mute this
    one only when there is no other key left to rotate to (see ``release``).
    A 2xx response and request-scoped client errors (other 4xx such as
    400/404/422) do neither — a bad request fails identically on every key, so
    rotating it would burn the whole pool.
    """
    if 200 <= status_code < 300:
        return False
    if status_code == 0:
        return True
    if status_code in _MUTABLE_4XX:
        return True
    return 500 <= status_code <= 599


def is_key_specific_status(status_code: int) -> bool:
    """Whether the status means the key itself is unusable (quota/auth/payment).

    Key-specific failures mute the key even when it is the only one left.
    Transient / provider-side failures (408/425, 5xx, network) instead keep the
    last usable key alive so a single blip cannot take a sole-key route offline.
    """
    return status_code in _KEY_SPECIFIC_STATUSES


class ReleaseOutcome(IntEnum):
    """What ``KeyPool.release`` decided, and therefore what the caller does next.

    Ordered so that ``PROPAGATE`` is falsy and the two rotate outcomes are truthy:
    ``if not pool.release(...)`` still reads as "nothing to rotate to", which is
    the shape every call site used when ``release`` returned a bare bool.

    Attributes:
        PROPAGATE: nothing to rotate to (or nothing worth rotating for) — the
            caller raises the upstream error.
        ROTATED: the caller should try another key, and the failing key was left
            selectable. Rotation is the first response to a failure, so this is
            the common outcome for a pool with more than one usable key.
        MUTED: the caller should try another key, and the failing key was put in
            cooldown because there was nothing left for *this* caller to rotate
            onto. The caller usually has no attempts left either, and surfaces
            the upstream error.
    """

    PROPAGATE = 0
    ROTATED = 1
    MUTED = 2


DEFAULT_MIN_ROLE = "free"


def normalize_min_role(min_role: str | None) -> str:
    """Return a validated per-key ``min_role``, defaulting to no reservation.

    Unknown or empty values fall back to ``"free"`` (unreserved) rather than
    raising: a key that cannot be interpreted must keep serving traffic, and the
    admin API validates the value before it is ever persisted.
    """
    if isinstance(min_role, str) and min_role in ROLE_RANK:
        return min_role
    return DEFAULT_MIN_ROLE


class KeyPoolExhausted(Exception):
    """Raised by ``KeyPool.acquire`` when no key is usable by the caller.

    Either every key is in cooldown or already tried by this request, or the
    ones still usable are all reserved for a higher tier than the caller holds
    (see ``KeyPoolRoleRestricted``), or the pool holds no key at all (see
    ``KeyPoolEmpty``).
    """


class KeyPoolRoleRestricted(KeyPoolExhausted):
    """No key for *this caller*, though the pool can still serve someone else.

    Split out from plain ``KeyPoolExhausted`` so operators can tell the two
    apart in health logs. Neither subtype is counted against endpoint health:
    both are raised by ``acquire()`` before anything is sent, so neither is
    evidence about the endpoint (see ``EndpointHealthRegistry.record_failure``).
    The distinction is diagnostic only — "reserved above this caller's tier"
    (the endpoint is happily serving the tiers that own those keys) versus
    "every key muted or removed" (the tail of a provider 429/auth storm).

    Subclasses ``KeyPoolExhausted`` so existing handlers (the 429 mapping on the
    Anthropic surface, the router's fallback chain) keep their behavior without
    change; only the health-accounting log label looks for the distinction.
    """


class KeyPoolEmpty(KeyPoolExhausted):
    """The pool holds no key at all, so it has nothing to send for anyone.

    Every slot is removed: an administrator deleted or disabled the provider's
    last key, or the one key the route pins, or the route may no longer send
    requests without one (see ``dynamic_keys``). No caller's role, cooldown or
    exclusion has anything to do with it, and waiting does not help, so the
    surfaces answer 503 where the other exhaustion cases answer 429 (a client
    told it was rate-limited would back off and retry against a route that
    cannot serve until it holds a key again). Like the other subtypes it is
    raised before anything is sent, so endpoint health does not count it, and
    the route serves again as soon as it holds a key.

    Which key brings it back depends on the route: a key added or re-enabled
    for the provider reaches every route of it except one pinned to a single
    key, which takes only that key (``dynamic_keys.add_key_to_provider``). Such
    a route needs its key re-enabled, or another key set on the route.

    Subclasses ``KeyPoolExhausted`` so the router's fallback chain and every
    handler written for the parent keep working: a model with another usable
    route still falls back to it.
    """

    @classmethod
    def for_provider(cls, provider_label: str) -> KeyPoolEmpty:
        """Return the error for *provider_label*, worded for the operator who must fix it.

        Names the provider, as the other key-pool errors do: the text goes to
        logs and operator surfaces, and the client-facing scrubbers replace it
        (``serving.exceptions.scrub_error_for_user``). Gives the remedy for a
        route pinned to one key as well, since a pool cannot tell whether its
        route is pinned, and a key added for the provider never reaches one.
        """
        return cls(
            f"No API key is left for this route (provider {provider_label!r}): add or "
            "re-enable one in Admin → Routing → Providers. A route pinned to one key "
            "takes only that key: re-enable it, or set another key on the route in "
            "Admin → Routing → Routes"
        )


@dataclass
class _Refusals:
    """The 402 and 403 answers a key gave since it last served anyone.

    While a single caller has met them they may be about its requests. They then
    count here instead of in ``_KeyState``, by the same rules, and mute the key for
    that caller alone.
    """

    caller: str | None = None
    met_by_others: bool = False
    consecutive_failures: int = 0
    cooldown_until: float = 0.0


@dataclass
class _KeyState:
    key: str
    cooldown_until: float = 0.0  # monotonic timestamp
    removed: bool = False
    # Lowest role allowed to use this key. ``"free"`` (the default) means the
    # key is shared by every tier; anything higher reserves it.
    min_role: str = DEFAULT_MIN_ROLE
    # Consecutive mute-worthy failures since the last 2xx, used to back off
    # the sole-remaining-key mute duration (see release()). Reset on success;
    # request-scoped 4xx (never mute-worthy either way) leaves it untouched
    # since it says nothing about this key's own health.
    consecutive_failures: int = 0
    refusals: _Refusals = field(default_factory=_Refusals)

    def muted_for(self, caller: str | None, now: float) -> bool:
        """Whether the key sits out at *now*, for everyone or for *caller* alone."""
        own = self.refusals
        return self.cooldown_until > now or (own.caller == caller and own.cooldown_until > now)


@dataclass(slots=True)
class _Affinity:
    key_index: int
    expires_at: float  # monotonic timestamp
    # The role this binding was created for. Kept so a tier change can tell whose
    # *preferred* key moved: reserving a key is supposed to pull entitled traffic
    # onto it, and a binding made before the change would otherwise hold that
    # traffic on a shared key for the rest of the TTL.
    role: str | None = None


def _role_may_use(role: str | None, state: _KeyState) -> bool:
    """Whether a caller holding *role* is entitled to this key.

    ``role=None`` is an unrestricted internal caller (health probe, warmup) and
    may use any key. Everyone else must meet the key's ``min_role``.
    """
    if state.min_role == DEFAULT_MIN_ROLE:
        return True
    if role is None:
        return True
    return has_role(role, state.min_role)


@dataclass
class Lease:
    """Round-trip token returned by ``KeyPool.acquire`` and consumed by ``release``.

    ``role`` is the caller's role at acquire time (None for an unrestricted
    internal caller). ``release`` replays it so the sole-remaining-key backoff is
    judged against the keys *this* caller could have rotated to — a key reserved
    for a higher tier is not a fallback for a free-tier request.

    ``caller`` is who the request is for (``req_ctx.caller``), or None for a
    request nobody is behind. ``release`` tells one caller's refusals from
    everyone's by it, which the affinity key cannot do: an account may hold many.
    """

    key_index: int
    affinity_key: str | None
    role: str | None = None
    caller: str | None = None


class KeyPool:
    """Hands out API keys sequentially, muting a key on a key-specific error."""

    AFFINITY_TTL_SECONDS: float = 300.0  # 5 minutes
    # 20 seconds — how long a key sits out once a failure has nowhere left to
    # rotate to. Short on purpose: muting is a last resort here (rotation is
    # tried first), so the window only has to outlast the failure that caused
    # it, and a key whose quota window has already rolled over should not be
    # held out of service for minutes afterwards.
    MUTE_SECONDS: float = 20.0
    MAX_AFFINITY_ENTRIES: int = 50_000
    # Sole-remaining-key backoff for key-specific failures (429/401/402/403):
    # tolerate this many consecutive failures with no mute at all, then start
    # muting at BASE_SECONDS and double on each further consecutive failure,
    # capped at MUTE_SECONDS. With the ceiling at 20s the ramp is effectively
    # 15s then 20s, which is the intent: the free passes do the blip absorbing,
    # the mute only paces a key that keeps failing.
    SOLE_KEY_BACKOFF_THRESHOLD: int = 2
    SOLE_KEY_BACKOFF_BASE_SECONDS: float = 15.0

    def __init__(
        self,
        keys: list[str],
        provider_label: str,
        min_roles: dict[str, str] | None = None,
    ) -> None:
        if not keys:
            raise ValueError("KeyPool requires at least one key")
        roles = min_roles or {}
        # One slot per raw value. Two slots for the same credential would be two
        # independent tiers and cooldowns for one secret: re-tiering updates the
        # first, ``snapshot_min_roles`` reports the last, and selection can hand the
        # still-unreserved duplicate to a caller the reservation excludes. Nothing
        # upstream guarantees uniqueness — a route's ``api_keys`` in models.yaml can
        # name two env vars holding the same key — so dedupe here, where the
        # invariant belongs. First occurrence wins, preserving configured order.
        deduped: list[str] = []
        for key in keys:
            if key not in deduped:
                deduped.append(key)
        self._keys: list[_KeyState] = [
            _KeyState(key=k, min_role=normalize_min_role(roles.get(k))) for k in deduped
        ]
        self._affinity: OrderedDict[str, _Affinity] = OrderedDict()
        self._lock = threading.Lock()
        self._provider_label = provider_label

    def size(self, role: str | None = None) -> int:
        """Return how many active (non-removed) keys *role* is allowed to use.

        ``role=None`` counts every active key (unrestricted internal caller).
        Muted keys still count — this bounds the caller's rotation attempts, and a
        key that recovers mid-loop should be reachable. Callers asking "could this
        pool serve a request *right now*" want ``can_serve_role`` instead.
        """
        with self._lock:
            return sum(1 for s in self._keys if not s.removed and _role_may_use(role, s))

    def can_serve_role(self, role: str | None = None, *, caller: str | None = None) -> bool:
        """Whether ``acquire`` could hand *caller*, holding *role*, a key at this moment.

        Same question ``acquire`` answers, so cooldown counts: a pool whose only
        key for this caller is muted cannot serve it now, even though ``size``
        counts that key. Used where a caller is committed to one pool up front and
        has no rotation loop to recover in — picking a muted pool there turns into a
        hard failure instead of a fallback.
        """
        with self._lock:
            now = time.monotonic()
            return self._pick_first_available_locked(now, role, caller=caller) is not None

    def snapshot_keys(self) -> list[str]:
        """Return a snapshot of every active key currently in the pool."""
        with self._lock:
            return [s.key for s in self._keys if not s.removed]

    def snapshot_min_roles(self) -> dict[str, str]:
        """Return ``{key: min_role}`` for every active key in the pool."""
        with self._lock:
            return {s.key: s.min_role for s in self._keys if not s.removed}

    def add_key(self, key: str, *, min_role: str | None = None) -> int:
        """Add a key to the pool, returning its slot index.

        Idempotent: if ``key`` is already present (active or removed), the
        existing slot is reactivated and returned. Otherwise a new slot is
        appended. ``min_role`` reserves the key for that tier and above; passing
        None on a re-add leaves an existing slot's reservation untouched.

        Bindings are re-evaluated whenever this changes what the pool holds, not
        only when a tier moves. Re-enabling a reserved key restores its slot with
        the tier it already had, so a tier-only check sees nothing to do — while an
        entitled caller that fell back to a shared key during the outage would keep
        draining it for the rest of the affinity TTL, with its reserved key sitting
        available again.
        """
        now = time.monotonic()
        with self._lock:
            for idx, state in enumerate(self._keys):
                if state.key != key:
                    continue
                reactivated = state.removed
                state.removed = False
                retiered = False
                if min_role is not None:
                    normalized = normalize_min_role(min_role)
                    retiered = state.min_role != normalized
                    state.min_role = normalized
                if reactivated or retiered:
                    self._drop_repointed_affinities_locked(now)
                return idx
            self._keys.append(_KeyState(key=key, min_role=normalize_min_role(min_role)))
            self._drop_repointed_affinities_locked(now)
            return len(self._keys) - 1

    def set_key_min_role(self, key: str, min_role: str | None) -> bool:
        """Re-tier an active key in place. Returns True when a key was updated.

        Every binding whose *preferred* key moved is dropped, so the next request
        re-picks. That covers two cases, and the second is easy to miss: a caller no
        longer entitled to the key it is bound to (correctness), and a caller that
        should now prefer a key it is *not* bound to. Reserving a key exists to pull
        entitled traffic onto it; without the second case an already-affine pro
        caller would keep draining shared capacity for the rest of the affinity TTL,
        which is exactly the capacity the reservation was meant to protect.

        Bindings are only re-evaluated when a declaration actually changes — a rare
        admin action — so prompt-cache warmth is not disturbed by ordinary traffic.
        """
        normalized = normalize_min_role(min_role)
        found = False
        now = time.monotonic()
        with self._lock:
            changed = False
            # Every matching slot, not just the first: the constructor dedupes, but
            # a slot tombstoned by ``remove_key`` keeps its value, so a re-add can
            # leave two slots for one credential. Updating one of them would leave
            # the other enforcing a tier nobody declared.
            for state in self._keys:
                if state.key != key or state.removed:
                    continue
                found = True
                if state.min_role == normalized:
                    continue
                state.min_role = normalized
                changed = True
            if changed:
                self._drop_repointed_affinities_locked(now)
        return found

    def _drop_repointed_affinities_locked(self, now: float) -> None:
        """Drop bindings that no longer point at what selection would choose now.

        Takes *now* from the caller so one clock read decides both the re-tier and
        the re-evaluation, as ``acquire`` does for its own selection.
        """
        preferred_by_role: dict[str | None, int | None] = {}
        stale: list[str] = []
        for affinity_key, entry in self._affinity.items():
            bound = self._keys[entry.key_index]
            # Gone for good: the slot is tombstoned, so this binding can never be
            # honored again. Distinct from *muted*, which is transient — a binding to
            # a cooling-down key is merely inert, since ``acquire`` re-picks around it
            # without consulting it, and keeping it preserves the caller's return to
            # that key once the mute lifts.
            if bound.removed or not _role_may_use(entry.role, bound):
                stale.append(affinity_key)
                continue
            if entry.role not in preferred_by_role:
                preferred_by_role[entry.role] = self._pick_first_available_locked(now, entry.role)
            preferred = preferred_by_role[entry.role]
            # Nothing usable for this role right now: leave the binding be rather
            # than churn it for a choice that does not exist.
            if preferred is None:
                continue
            if preferred != entry.key_index:
                stale.append(affinity_key)
        for affinity_key in stale:
            del self._affinity[affinity_key]

    def remove_key(self, key: str) -> bool:
        """Mark a key as removed and re-evaluate bindings.

        Returns True if the key was present and removed, False otherwise.
        Slots are tombstoned (not popped) so existing key indices remain
        stable for in-flight leases.

        Bindings pointing at the departing key obviously have to go, but so do any
        whose *preferred* key it was standing in front of — removing a key shifts
        selection for every role that could use it, the mirror of what re-adding one
        does.
        """
        now = time.monotonic()
        with self._lock:
            for state in self._keys:
                if state.key == key and not state.removed:
                    state.removed = True
                    self._drop_repointed_affinities_locked(now)
                    return True
            return False

    def affinity_count(self) -> int:
        """Return the number of active per-user affinity entries."""
        return len(self._affinity)

    def acquire(
        self,
        affinity_key: str | None,
        *,
        role: str | None = None,
        exclude: Collection[int] = (),
        caller: str | None = None,
    ) -> tuple[str, Lease]:
        """Return (api_key, lease) for the caller, creating affinity as needed.

        Keys reserved above *role* are invisible to this call — they are neither
        selected nor honored through an existing affinity binding. ``role=None``
        is an unrestricted internal caller.

        *exclude* names key slots this request has already tried, so a rotation
        loop advances past them even though they are not muted — which, since
        rotation now happens before muting, is the usual state of a key that just
        failed. It is per-call and never persisted: the excluded keys stay
        selectable for every other caller. An existing affinity binding onto an
        excluded key is dropped rather than honored, so the re-pick that follows
        rebinds the caller onto the key that ends up serving the request instead
        of sending its next request back to the one that just failed.

        *caller* goes into the lease for ``release``. A key muted for that caller
        alone is passed over like one muted for everyone.

        Raises:
            KeyPoolEmpty: if the pool holds no key at all, whatever the caller's
                role or exclusions.
            KeyPoolExhausted: if every key the caller may use is in cooldown or
                excluded (or the caller may use none at all). Exhaustion caused
                by *exclude* is always this plain class, never the health-exempt
                ``KeyPoolRoleRestricted``: the caller had keys and watched the
                endpoint fail on every one of them.
        """
        with self._lock:
            now = time.monotonic()
            self._maybe_sweep_locked(now)

            idx = self._bound_key_locked(affinity_key, now, role, exclude, caller)
            if idx is not None:
                return self._keys[idx].key, Lease(idx, affinity_key, role, caller)
            if affinity_key is not None:
                # Drop stale or unusable affinity; we'll re-pick below.
                self._affinity.pop(affinity_key, None)

            idx = self._pick_first_available_locked(now, role, exclude, caller)
            if idx is None:
                prefix = (
                    f"No usable API key for provider {self._provider_label!r} "
                    f"(role={role or 'unrestricted'}, {len(self._keys)} configured): "
                )
                # Exclusions are this request's own doing, so they are answered
                # before the tier question. A caller that had keys and burned
                # them all has watched the endpoint fail on every one: that is a
                # real endpoint failure and must never be excused from endpoint
                # health, however healthy the pool looks to some other tier whose
                # reserved key this caller never touched.
                if self._pick_first_available_locked(now, role, caller=caller) is not None:
                    raise KeyPoolExhausted(
                        prefix + "every key the caller may use was already tried by this request"
                    )
                # Not one key left for anyone (see ``KeyPoolEmpty``). Asked
                # before the questions below, which are about keys the pool
                # holds: no cooldown ends it and no tier change helps, so it is
                # a configuration problem, not a rate limit.
                if all(state.removed for state in self._keys):
                    raise KeyPoolEmpty.for_provider(self._provider_label)
                # Nothing usable even ignoring exclusions. Now the original
                # question stands: "this endpoint is down" or "this endpoint has
                # nothing for your tier"? If an unrestricted caller could still be
                # served, the pool is healthy and only this caller is shut out.
                unrestricted = self._pick_first_available_locked(now, None, caller=caller)
                error = KeyPoolExhausted if unrestricted is None else KeyPoolRoleRestricted
                raise error(
                    prefix + "every key the caller may use is muted or reserved for a higher tier"
                )

            if affinity_key is not None:
                self._record_affinity_locked(affinity_key, idx, now, role)
            return self._keys[idx].key, Lease(idx, affinity_key, role, caller)

    def acquire_with(
        self,
        affinity_key: str | None,
        admit: Callable[[str], T | None],
        *,
        role: str | None = None,
        exclude: Collection[int] = (),
        caller: str | None = None,
    ) -> tuple[str, Lease, T] | None:
        """Return ``(api_key, lease, admitted)`` for the first key *admit* takes, or None.

        Keys are offered to *admit* in the order :meth:`acquire` prefers them --
        the caller's bound key first, then reservation and configuration order --
        and it returns what lets the request use that key now (an outbound slot)
        or None when it cannot. A pooled adapter asks this before it queues on a
        key, so a request does not wait on a full key while a sibling has room.

        A binding whose key is passed over this way is kept, not repointed: the
        key is only busy, and the caller's next request goes back to it. A caller
        with no binding, or one :meth:`acquire` would drop (stale, excluded,
        muted, another role's), is bound to the key that admitted it. None, with
        nothing changed, when no usable key admits; :meth:`acquire` then chooses
        the key to wait on.
        """
        with self._lock:
            now = time.monotonic()
            self._maybe_sweep_locked(now)
            bound = self._bound_key_locked(affinity_key, now, role, exclude, caller)
            order = self._usable_in_order_locked(now, role, exclude, caller)
            if bound is not None:
                order = [bound, *(i for i in order if i != bound)]
            for idx in order:
                admitted = admit(self._keys[idx].key)
                if admitted is None:
                    continue
                if affinity_key is not None and bound is None:
                    self._record_affinity_locked(affinity_key, idx, now, role)
                return self._keys[idx].key, Lease(idx, affinity_key, role, caller), admitted
            return None

    def _bound_key_locked(
        self,
        affinity_key: str | None,
        now: float,
        role: str | None,
        exclude: Collection[int],
        caller: str | None,
    ) -> int | None:
        """Return the key *affinity_key* is bound to, if this call may still use it.

        The binding must be unexpired, its key not cooled down, removed, excluded
        or reserved above the caller (a role can change, or the key can be
        re-tiered, under a live binding), and it must have been created for this
        same role.

        The role match is what keeps reservation working whenever an affinity key
        is shared by callers of different tiers — internal traffic with no caller
        identity all lands on the single ``_anon`` entry, and one credential can
        be issued to users of two roles. Without it, one free request binds that
        entry to a shared key and every later pro request inherits it — entitled
        traffic keeps draining shared capacity, and because the entry still
        records ``free`` even a re-tier cannot repoint it. The unsafe direction is
        already covered by ``_role_may_use`` (a free caller can never inherit a
        binding to a reserved key); this is the preference direction.

        A ``None`` *affinity_key* is an explicit non-sticky caller: unresolved
        anonymous requests have no identity we can safely share, while internal
        probes use their explicit ``_anon`` sentinel.
        """
        existing = self._affinity.get(affinity_key) if affinity_key is not None else None
        if existing is None:
            return None
        bound = self._keys[existing.key_index]
        if (
            now < existing.expires_at
            and existing.role == role
            and not bound.removed
            and not bound.muted_for(caller, now)
            and existing.key_index not in exclude
            and _role_may_use(role, bound)
        ):
            return existing.key_index
        return None

    def _usable_in_order_locked(
        self,
        now: float,
        role: str | None = None,
        exclude: Collection[int] = (),
        caller: str | None = None,
    ) -> list[int]:
        """Return every key *caller*, holding *role*, may use now, in the order of preference.

        The order of :meth:`_pick_first_available_locked`, which takes the first.
        """
        candidates = sorted(
            (-ROLE_RANK.get(state.min_role, 0), i)
            for i, state in enumerate(self._keys)
            if not state.removed
            and not state.muted_for(caller, now)
            and i not in exclude
            and _role_may_use(role, state)
        )
        return [i for _, i in candidates]

    def is_key_usable_now(
        self, raw_key: str, *, role: str | None = None, caller: str | None = None
    ) -> bool:
        """Return whether *caller*, holding *role*, may still use *raw_key*.

        That is, whether the key is not revoked, not muted and not reserved for a
        higher tier.
        """
        with self._lock:
            now = time.monotonic()
            return any(
                not state.removed
                and not state.muted_for(caller, now)
                and state.key == raw_key
                and _role_may_use(role, state)
                for state in self._keys
            )

    def _pick_first_available_locked(
        self,
        now: float,
        role: str | None = None,
        exclude: Collection[int] = (),
        caller: str | None = None,
    ) -> int | None:
        """Return the index of the best key *caller*, holding *role*, may use, or None.

        Sequential selection: traffic concentrates on the earliest key that is
        neither removed nor muted, and only advances to a later key once the
        earlier ones are muted or excluded.

        Reservation reorders that scan rather than replacing it: keys reserved
        for the highest tier the caller still qualifies for come first, then
        configuration order within a tier. An entitled caller therefore spends
        the capacity set aside for it before falling back to the shared keys the
        lower tiers depend on.
        """
        return next(iter(self._usable_in_order_locked(now, role, exclude, caller)), None)

    def _record_affinity_locked(
        self,
        affinity_key: str,
        key_index: int,
        now: float,
        role: str | None,
    ) -> None:
        """Bind *affinity_key* at the tail and enforce the memory ceiling.

        ``acquire`` never renews an existing binding's TTL on hit, so moving
        every fresh write to the tail keeps ``_affinity`` ordered by expiry.
        """
        self._affinity[affinity_key] = _Affinity(
            key_index=key_index,
            expires_at=now + self.AFFINITY_TTL_SECONDS,
            role=role,
        )
        self._affinity.move_to_end(affinity_key)
        while len(self._affinity) > self.MAX_AFFINITY_ENTRIES:
            self._affinity.popitem(last=False)

    def _maybe_sweep_locked(self, now: float) -> None:
        """Drop expired affinity entries from the oldest end of the table."""
        while self._affinity:
            _, oldest = next(iter(self._affinity.items()))
            if oldest.expires_at > now:
                break
            self._affinity.popitem(last=False)

    def release(
        self, lease: Lease, *, status_code: int | None, tried: Collection[int] = ()
    ) -> ReleaseOutcome:
        """Report the request outcome and say what the caller should do next.

        ``status_code=None`` is a NEUTRAL release: the outcome is unknown
        (e.g. a mid-open I/O error that may have fired after the upstream
        already returned 2xx). The key is released completely unchanged —
        neither muted nor credited with a success. Releasing such failures
        as 200 would reset ``consecutive_failures`` and defeat the sole-key
        backoff during a sustained outage that mixes 429s with resets.

        Rotation is the first response to a failure worth rotating for
        (``should_mute_status``: 429, 401/402/403, 408/425, 5xx, and non-HTTP
        failures signalled by ``status_code == 0``). While the caller still has
        an untried usable key, the outcome is ``ROTATED`` and the failing key is
        left selectable: a blip on one key costs that request a retry elsewhere,
        not the key's place in the pool. A 2xx response and request-scoped client
        errors (other 4xx) ``PROPAGATE`` — the latter fail identically on every
        key, so rotating would burn the pool on one bad request.

        Muting is the last resort, reached only once *this* caller has nowhere
        left to rotate: every other key it may use is muted, removed, or named in
        *tried*. Then:

        - A transient / provider-side failure (408/425/5xx/network) still never
          mutes the *last usable* key, so a single upstream blip cannot take a
          sole-key route offline (subsequent requests would otherwise hit
          KeyPoolExhausted without even attempting the provider). With other
          keys alive but already tried, it mutes for ``MUTE_SECONDS``.
        - Key-specific failures (quota/auth/payment: 429/401/402/403) mute for
          ``MUTE_SECONDS`` — except on the last usable key, where there is
          nowhere to rotate even on a later request: that key gets
          ``SOLE_KEY_BACKOFF_THRESHOLD`` consecutive failures for free, then
          backs off from ``SOLE_KEY_BACKOFF_BASE_SECONDS``, doubling per
          additional consecutive failure, capped at ``MUTE_SECONDS`` — tolerant
          of a momentary blip, still self-protecting against a sustained outage
          or genuinely exhausted key.
        - A 402 or 403 that only the lease's caller has met since the key last
          served anyone may be about the request, so it counts and mutes as above
          for that caller alone. A second caller's counts for everyone at once, as
          does one with no caller.

        A total outage still converges on a fully muted pool, one key per
        request: each request rotates through the keys that are up, and the last
        one it reaches takes the mute. As keys drop out the march gets shorter,
        until ``acquire`` raises ``KeyPoolExhausted`` and endpoint health sees
        the endpoint fail as a whole.

        Args:
            lease: the lease returned by ``acquire``.
            status_code: HTTP status code, 0 for non-HTTP failures
                (timeouts / network errors), or None for a neutral release.
            tried: key slots this request has already used, including this
                lease's own — a rotation loop records the key before using it, so
                its ``tried`` is never empty. Empty (the default) therefore means
                no rotation loop is driving this release: the caller cannot
                rotate, and the mute path applies. That is the right reading for
                a mid-stream failure, where the upstream has already started
                answering and only the next request can move elsewhere.

        Returns:
            A ``ReleaseOutcome``: ``ROTATED`` or ``MUTED`` if the caller should
            try another key, ``PROPAGATE`` if it should surface the error.
        """
        if status_code is None:
            return ReleaseOutcome.PROPAGATE
        if not should_mute_status(status_code):
            if 200 <= status_code < 300:
                with self._lock:
                    state = self._keys[lease.key_index]
                    state.consecutive_failures = 0
                    state.refusals = _Refusals()
            return ReleaseOutcome.PROPAGATE
        with self._lock:
            now = time.monotonic()
            state = self._keys[lease.key_index]
            # Where this failure counts: for everyone, or for this caller alone.
            streak: _KeyState | _Refusals = state
            if status_code in _MAYBE_REQUEST_STATUSES and lease.caller is not None:
                refusals = state.refusals
                if refusals.caller is None:
                    refusals.caller = lease.caller
                elif refusals.caller != lease.caller:
                    refusals.met_by_others = True
                if not refusals.met_by_others:
                    streak = refusals
            streak.consecutive_failures += 1

            # Rotate before muting: somewhere untried to go means this failure
            # costs the request one retry, not the key its place in the pool.
            # The streak above still counts, so a key that keeps failing is
            # already partway through its backoff when the mute path is reached.
            #
            # An empty ``tried`` is the "no rotation loop behind this release"
            # signal, not "nothing tried yet": a loop records the key it is about
            # to use before it can fail, so its ``tried`` always holds at least
            # this lease. Such a caller cannot rotate, and falls straight to the
            # mute path below.
            if tried and self._has_other_usable_key_locked(lease, now, tried):
                return ReleaseOutcome.ROTATED

            is_sole_key = not self._has_other_usable_key_locked(lease, now)

            if not is_key_specific_status(status_code):
                if is_sole_key:
                    # Transient error on the only usable key — keep it in service.
                    return ReleaseOutcome.PROPAGATE
                streak.cooldown_until = now + self.MUTE_SECONDS
                return ReleaseOutcome.MUTED

            if is_sole_key:
                if streak.consecutive_failures <= self.SOLE_KEY_BACKOFF_THRESHOLD:
                    # A couple of free passes — there's no key to rotate to
                    # anyway, so a single blip shouldn't cost a blackout.
                    return ReleaseOutcome.PROPAGATE
                backoff_step = min(
                    streak.consecutive_failures - self.SOLE_KEY_BACKOFF_THRESHOLD - 1,
                    8,  # 2**8 * BASE already exceeds MUTE_SECONDS; caps the exponent
                )
                duration = min(
                    self.SOLE_KEY_BACKOFF_BASE_SECONDS * (2**backoff_step),
                    self.MUTE_SECONDS,
                )
                streak.cooldown_until = now + duration
                return ReleaseOutcome.MUTED

            streak.cooldown_until = now + self.MUTE_SECONDS
            return ReleaseOutcome.MUTED

    def _has_other_usable_key_locked(
        self, lease: Lease, now: float, tried: Collection[int] = ()
    ) -> bool:
        """Whether another key the leaseholder may use is active and not muted.

        Judged from the leaseholder's perspective: a key reserved above its role
        is not somewhere this caller can rotate to, so it must not cancel the
        sole-key protection that keeps the caller's last key in service. Keys in
        *tried* do not count either: this request just watched them fail.
        """
        exclude = {lease.key_index, *tried}
        return bool(self._usable_in_order_locked(now, lease.role, exclude, lease.caller))
