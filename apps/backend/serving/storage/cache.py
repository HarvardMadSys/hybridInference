"""Pluggable caching layer for OperationalStore.

CachedOperationalStore wraps any OperationalStore and caches hot-path reads
behind a CacheBackend interface. The backend interface and the default
in-memory implementation live in :mod:`serving.storage.cache_backend`.
"""

from __future__ import annotations

import math
from functools import wraps
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, TypeVar

from .base import (
    OperationalStore,
    ResetRedemption,
    Row,
)
from .cache_backend import CacheBackend, _snapshot
from .organizations import DELETED, UPDATED
from .phone_auth import PHONE_UNBOUND
from .sso import LINKED

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Sequence
    from datetime import datetime
    from decimal import Decimal

    from serving.audit import AuditActor

    from .base import AccountKeyDeleteResult, BrowserSignIn, PromotionTrigger


# ---------------------------------------------------------------------------
# Cached wrapper
# ---------------------------------------------------------------------------

# TTLs (seconds)
_AUTH_CONTEXT_TTL = 30
_USER_TTL = 60
_HEALTH_TTL = 5
# Whether an access token's session is still live. Every revocation made
# through this store clears the entries it affects at once; this bounds only
# one made elsewhere (another worker, the password-reset command).
_SESSION_TTL = 20
# The tag every session-liveness entry carries besides its account's, so a
# revocation that names no account clears them all without scanning the cache.
_ALL_SESSIONS_TAG = "session-all"


def _audit_entry_ttl(row: Row) -> int:
    """Return how long an audit row may be cached, never past its expiry.

    Returns 0 for a row that must not be cached at all.

    Every other state this row reports changes through a write that
    :class:`CachedOperationalStore` invalidates on. A key reaching its deadline
    changes none, so the remaining time is the only thing that can stop a
    ``key_expired: False`` answer from outliving the fact. It only ever
    shortens the normal TTL, never extends it.

    Both inputs come from the row, and deliberately so. The flag says whether
    the credential has expired and ``expires_in_sec`` says how long that answer
    holds; both are measured by the database. Subtracting a stored deadline
    from this process's clock instead would extend the window by whatever the
    gateway runs behind the database -- twenty seconds of skew would keep a
    key cached as live for twenty seconds past its deadline.
    """
    if row.get("key_expired"):
        # Already expired, as the database evaluated it. That answer no longer
        # changes, so the entry has nothing to outlive.
        return _AUTH_CONTEXT_TTL
    remaining = row.get("expires_in_sec")
    if not isinstance(remaining, (int, float)) or isinstance(remaining, bool):
        # No deadline, or a store that does not report one.
        return _AUTH_CONTEXT_TTL
    if remaining >= _AUTH_CONTEXT_TTL:
        return _AUTH_CONTEXT_TTL
    # Truncated, never rounded up: a second of rounding is a second of the row
    # outliving the deadline it exists to respect, and the lookup's own latency
    # has already eaten into the window before this value is used. Under a
    # second there is no whole second left to give, so the row is not cached at
    # all -- including when the remainder has gone negative while the flag
    # still says live, which is the two disagreeing across one query rather
    # than evidence the credential expired. Not caching costs little even
    # under a flood: the only path that asks is the blocked one, where
    # ``bounded_enrichment`` already caps lookups at eight at a time and sheds
    # the rest.
    return max(0, math.floor(remaining))


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _forward(
    method: Callable[Concatenate[OperationalStore, _P], Coroutine[Any, Any, _R]],
) -> Callable[Concatenate[CachedOperationalStore, _P], Coroutine[Any, Any, _R]]:
    """Delegate an uncached operation with the signature from OperationalStore."""
    name = method.__name__

    # Preserve the signature without copying the ABC's __isabstractmethod__ flag.
    @wraps(method, updated=())
    async def forward(self: CachedOperationalStore, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        return await getattr(self._store, name)(*args, **kwargs)

    return forward


class CachedOperationalStore(OperationalStore):
    """Transparent caching proxy over any OperationalStore.

    Cached reads:
        - get_auth_context_by_key_hash  (30 s)
        - get_auth_context_lightweight  (30 s)
        - get_key_owner_for_audit       (30 s)
        - get_user_by_id                (60 s)
        - session_is_live               (20 s)
        - get_suspended_organization    (60 s)
        - health_check                  ( 5 s)

    Write-through invalidation:
        - revoke_key / rotate_key / update_key      → invalidate key caches
        - delete_user / update_user_fields          → invalidate user cache
        - approve_user / reject_user                → invalidate user + auth caches
        - every write that revokes or deletes sessions → invalidate session liveness

    Invalidation is per account wherever the write names one. Each auth entry
    is published with a tag naming the account its key belongs to (the row's
    ``user_id``), and each session entry with its account's, so a write about
    one account evicts that account's entries through the cache's tag index
    -- no scan of every key, and no flush of every other account's cached
    auth. Only a write that changes every account at once (a role's quota) or
    names none (revoking one session by id) still clears a whole namespace;
    the sessions' through a tag every session entry carries, the auth one's
    with a pattern.
    An account-addressed key write (``rotate_key``, ``update_key_settings``)
    evicts the tag of the account id it was given: every path that creates a
    key sets ``account_id`` to the key's ``user_id``, and the baseline
    backfilled older rows the same way.

    Use ``_forward`` for operations that neither read nor invalidate the cache.
    """

    def __init__(self, store: OperationalStore, cache: CacheBackend) -> None:
        self._store = store
        self._cache = cache

    # -- cache key helpers ---------------------------------------------------

    @staticmethod
    def _auth_key(key_hash: str) -> str:
        return f"auth:{key_hash}"

    @staticmethod
    def _auth_light_key(key_hash: str) -> str:
        return f"auth_light:{key_hash}"

    @staticmethod
    def _auth_audit_key(key_hash: str) -> str:
        # Deliberately inside the ``auth_light:`` namespace -- see
        # get_key_owner_for_audit for why it shares the existing invalidation.
        return f"auth_light:audit:{key_hash}"

    @staticmethod
    def _suspended_organization_key(user_id: str) -> str:
        # Inside the ``auth_light:`` namespace, like the audit identity: every
        # eviction of all auth entries then clears this answer too. An account
        # id is no key hash, and the prefix keeps the two apart.
        return f"auth_light:organization-suspended:{user_id}"

    @staticmethod
    def _user_key(user_id: str) -> str:
        return f"user:{user_id}"

    @staticmethod
    def _session_key(user_id: str, sid: str) -> str:
        return f"session:{user_id}:{sid}"

    @staticmethod
    def _user_auth_tag(user_id: str) -> str:
        # Tags are an index beside the keys, matched exactly: an id containing
        # glob characters names only itself.
        return f"auth-user:{user_id}"

    @staticmethod
    def _user_sessions_tag(user_id: str) -> str:
        return f"session-user:{user_id}"

    @classmethod
    def _auth_entry_tags(cls, row: Row) -> tuple[str, ...]:
        """The tags an auth entry is published with: its key's account.

        Empty for a row that names no account. Such a row is not cached at
        all: no account's invalidation could reach it, so it would outlive
        any change short of a flush of every account's entries. Every row the
        stores return names one (``api_keys.user_id`` is NOT NULL).
        """
        user_id = row.get("user_id")
        return (cls._user_auth_tag(str(user_id)),) if user_id else ()

    @staticmethod
    def _health_key() -> str:
        return "health"

    @property
    def pool(self) -> Any:
        """Expose underlying store's connection pool, if available (PostgreSQL only)."""
        return getattr(self._store, "_pool", None)

    def on_connection(self, connection: Any) -> OperationalStore:
        """The wrapped store on one connection, uncached, for writes in the caller's transaction.

        Nothing it returns reads or fills this cache. Every method a
        configuration restore calls passes straight through it anyway.
        """
        return self._store.on_connection(connection)  # type: ignore[attr-defined]

    # -- lifecycle (delegated, not cached) -----------------------------------

    initialize = _forward(OperationalStore.initialize)
    cleanup = _forward(OperationalStore.cleanup)

    # -- cached reads --------------------------------------------------------

    async def health_check(self) -> bool:
        """Return cached health status (5 s TTL)."""
        cached = await self._cache.get(self._health_key())
        if cached is not None:
            return cached
        result = await self._store.health_check()
        await self._cache.set(self._health_key(), result, _HEALTH_TTL)
        return result

    async def get_user_by_id(self, user_id: str) -> Row | None:
        """Return cached user row (60 s TTL).

        Generation-fenced: the generation observed before the read is captured,
        and the snapshot is only published if it still matches. An invalidation
        that races the read therefore wins, and a stale row never lands in the
        cache after the write that made it stale.

        Snapshot-isolated: the stored value and the returned value are deep
        copies of each other, so a consumer mutating one row cannot corrupt
        either the cache or a later read of the same key.
        """
        ck = self._user_key(user_id)
        cached = await self._cache.get(ck)
        if cached is not None:
            return _snapshot(cached)
        gen_before = self._cache.current_generation()
        result = await self._store.get_user_by_id(user_id)
        if result is not None:
            await self._cache.set_if_generation(
                ck, _snapshot(result), _USER_TTL, generation=gen_before
            )
        return result

    async def session_is_live(self, user_id: str, sid: str) -> bool:
        """Return whether the session is live, cached for 20 s and generation-fenced.

        Asked on every request a console token makes, so the answer is kept
        briefly; every write here that revokes or deletes a session clears the
        entries it affects (:meth:`_forget_sessions`), so a sign-out in this
        process takes effect on the next request. Both answers are kept: a
        session never comes back once it has ended, and a new one has a sid
        nothing has asked about yet.
        """
        ck = self._session_key(user_id, sid)
        cached = await self._cache.get(ck)
        if cached is not None:
            return bool(cached)
        gen_before = self._cache.current_generation()
        live = await self._store.session_is_live(user_id, sid)
        await self._cache.set_if_generation(
            ck,
            bool(live),
            _SESSION_TTL,
            generation=gen_before,
            tags=(self._user_sessions_tag(user_id), _ALL_SESSIONS_TAG),
        )
        return live

    async def _forget_sessions(self, user_id: str | None = None) -> None:
        """Drop cached session liveness: one account's, or every account's for None.

        Both go through the cache's tag index, so a sign-in, which forgets the
        account's earlier answers, or a sign-out, which names only a session,
        costs only the entries it removes rather than a scan of every key.
        """
        await self._cache.delete_tag(
            _ALL_SESSIONS_TAG if user_id is None else self._user_sessions_tag(user_id)
        )

    async def get_auth_context_by_key_hash(self, key_hash: str) -> Row | None:
        """Return cached auth context (30 s TTL), generation-fenced."""
        ck = self._auth_key(key_hash)
        cached = await self._cache.get(ck)
        if cached is not None:
            return _snapshot(cached)
        gen_before = self._cache.current_generation()
        result = await self._store.get_auth_context_by_key_hash(key_hash)
        if result is not None and (tags := self._auth_entry_tags(result)):
            await self._cache.set_if_generation(
                ck, _snapshot(result), _AUTH_CONTEXT_TTL, generation=gen_before, tags=tags
            )
        return result

    # The merged query (#185) reads spend on every request for the quota gate.
    # Caching the identity alone saves no round trip here.
    get_auth_context_with_spend = _forward(OperationalStore.get_auth_context_with_spend)

    async def get_auth_context_lightweight(self, key_hash: str) -> Row | None:
        """Return cached lightweight auth context (30 s TTL), generation-fenced."""
        ck = self._auth_light_key(key_hash)
        cached = await self._cache.get(ck)
        if cached is not None:
            return _snapshot(cached)
        gen_before = self._cache.current_generation()
        result = await self._store.get_auth_context_lightweight(key_hash)
        if result is not None and (tags := self._auth_entry_tags(result)):
            await self._cache.set_if_generation(
                ck, _snapshot(result), _AUTH_CONTEXT_TTL, generation=gen_before, tags=tags
            )
        return result

    async def get_key_owner_for_audit(self, key_hash: str) -> Row | None:
        """Return the cached audit identity for a presented key (30 s TTL).

        Worth caching even though it answers for dead credentials -- more so,
        in fact: its caller is the blocked-IP rejection path, where one refused
        source retries in a loop, and a revoked key is a *hit* here where the
        auth lookups keep missing.

        Keyed under the ``auth_light:`` namespace on purpose, so every
        invalidation this class already performs on a key or user write clears
        this entry too. A separate prefix would have to be added to a dozen
        call sites, and the one that got missed would keep labelling rows with
        a credential state the database no longer holds.

        Expiry is the exception that invalidation cannot cover: no write
        happens when a key's deadline passes, so there is no event to clear on
        and a row cached as "not expired" would keep saying so afterwards. The
        TTL is therefore capped at the time the database says is left.
        """
        ck = self._auth_audit_key(key_hash)
        cached = await self._cache.get(ck)
        if cached is not None:
            return _snapshot(cached)
        gen_before = self._cache.current_generation()
        result = await self._store.get_key_owner_for_audit(key_hash)
        if result is not None and (tags := self._auth_entry_tags(result)):
            ttl = _audit_entry_ttl(result)
            if ttl > 0:
                await self._cache.set_if_generation(
                    ck, _snapshot(result), ttl, generation=gen_before, tags=tags
                )
        return result

    # -- user writes (invalidate user cache) ---------------------------------

    async def update_user_fields(
        self, user_id: str, *, from_status: str | None = None, **fields: Any
    ) -> bool:
        """Delegate then invalidate the user, and its auth entries if a field they carry changed."""
        updated = await self._store.update_user_fields(user_id, from_status=from_status, **fields)
        # Also when nothing was written: the status the caller read may be a cached one.
        await self._cache.delete(self._user_key(user_id))
        if fields.keys() & {"role", "status", "max_concurrent_requests"}:
            await self.invalidate_user_auth_caches(user_id)
        return updated

    async def promote_listed_account(
        self,
        user_id: str,
        *,
        email: str,
        require_authenticator: bool,
        trigger: PromotionTrigger,
        password_hash: str | None = None,
    ) -> bool:
        """Delegate, then invalidate the user and its auth entries if its role changed."""
        promoted = await self._store.promote_listed_account(
            user_id,
            email=email,
            require_authenticator=require_authenticator,
            trigger=trigger,
            password_hash=password_hash,
        )
        if promoted:
            await self._cache.delete(self._user_key(user_id))
            await self.invalidate_user_auth_caches(user_id)
        return promoted

    async def suspend_user(
        self, user_id: str, *, from_status: str | None = None, **fields: Any
    ) -> bool:
        """Delegate then invalidate the user, its sessions and its keys' auth entries."""
        suspended = await self._store.suspend_user(user_id, from_status=from_status, **fields)
        await self._cache.delete(self._user_key(user_id))
        await self._forget_sessions(user_id)
        await self.invalidate_user_auth_caches(user_id)
        return suspended

    async def update_user_last_login(self, user_id: str) -> None:
        """Delegate then invalidate user cache."""
        await self._store.update_user_last_login(user_id)
        await self._cache.delete(self._user_key(user_id))

    async def record_research_consent(self, user_id: str) -> datetime | None:
        """Delegate then invalidate user cache."""
        consented_at = await self._store.record_research_consent(user_id)
        await self._cache.delete(self._user_key(user_id))
        return consented_at

    # Read through to the store to correct a cached user row.
    get_research_consent_at = _forward(OperationalStore.get_research_consent_at)

    async def delete_user(
        self,
        user_id: str,
        *,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        self_service: bool = False,
        actor: AuditActor | None = None,
    ) -> None:
        """Delegate then invalidate user + auth caches."""
        await self._store.delete_user(
            user_id,
            admin_id=admin_id,
            reason=reason,
            email=email,
            self_service=self_service,
            actor=actor,
        )
        await self._cache.delete(self._user_key(user_id))
        await self._forget_sessions(user_id)
        # Also purge any auth entries referencing this user's keys
        await self.invalidate_user_auth_caches(user_id)

    async def begin_hard_delete_user(self, user_id: str) -> str:
        """Claim a hard-delete in the wrapped store and invalidate caches."""
        claim_token = await self._store.begin_hard_delete_user(user_id)
        await self._cache.delete(self._user_key(user_id))
        await self.invalidate_user_auth_caches(user_id)
        return claim_token

    async def release_hard_delete_user_claim(self, user_id: str, claim_token: str) -> None:
        """Release a failed pre-fence claim and invalidate user caches."""
        await self._store.release_hard_delete_user_claim(user_id, claim_token)
        await self._cache.delete(self._user_key(user_id))
        await self.invalidate_user_auth_caches(user_id)

    async def resume_user(
        self,
        user_id: str,
        *,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        actor: AuditActor | None = None,
    ) -> None:
        """Delegate then invalidate user + auth caches."""
        await self._store.resume_user(
            user_id,
            admin_id=admin_id,
            reason=reason,
            email=email,
            actor=actor,
        )
        await self._cache.delete(self._user_key(user_id))
        await self.invalidate_user_auth_caches(user_id)

    async def hard_delete_user(
        self,
        user_id: str,
        *,
        claim_token: str,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        actor: AuditActor | None = None,
    ) -> dict[str, int]:
        """Delegate then invalidate user + auth caches."""
        counts = await self._store.hard_delete_user(
            user_id,
            claim_token=claim_token,
            admin_id=admin_id,
            reason=reason,
            email=email,
            actor=actor,
        )
        await self._cache.delete(self._user_key(user_id))
        await self._forget_sessions(user_id)
        await self.invalidate_user_auth_caches(user_id)
        return counts

    async def approve_user(self, user_id: str, *, admin_id: str, note: str | None = None) -> bool:
        """Delegate then invalidate user + auth caches."""
        approved = await self._store.approve_user(user_id, admin_id=admin_id, note=note)
        await self._cache.delete(self._user_key(user_id))
        # These two move ``users.status``, so they invalidate the auth
        # namespace like every other status write. It used to be enough to drop
        # the user entry, because the auth lookups filter on an active user and
        # a pending one was therefore never cached at all. That stopped being
        # true with ``get_key_owner_for_audit``, which caches a row whatever
        # state the account is in -- so without this a decision leaves rejection
        # rows labelled ``user_pending_approval`` for the rest of the TTL.
        await self.invalidate_user_auth_caches(user_id)
        return approved

    async def approve_users(
        self, user_ids: list[str], *, admin_id: str, note: str | None = None
    ) -> list[Row]:
        """Delegate then invalidate user + auth caches of every user approved."""
        approved = await self._store.approve_users(user_ids, admin_id=admin_id, note=note)
        for row in approved:
            # Same reason as approve_user above; a listed user left unchanged
            # keeps its entries.
            await self._cache.delete(self._user_key(row["id"]))
            await self.invalidate_user_auth_caches(row["id"])
        return approved

    async def reject_user(self, user_id: str, *, admin_id: str, reason: str) -> bool:
        """Delegate then invalidate user + auth caches."""
        rejected = await self._store.reject_user(user_id, admin_id=admin_id, reason=reason)
        await self._cache.delete(self._user_key(user_id))
        # Same reason as approve_user above.
        await self.invalidate_user_auth_caches(user_id)
        return rejected

    async def invalidate_auth_caches(self) -> None:
        """Evict all cached auth-context entries (cache-only, no DB write).

        For a change to every account at once; one account's change evicts its
        own entries (:meth:`invalidate_user_auth_caches`).
        """
        await self._cache.delete_pattern("auth:*")
        await self._cache.delete_pattern("auth_light:*")

    async def invalidate_user_auth_caches(self, user_id: str) -> None:
        """Evict the cached auth entries of *user_id*'s keys (cache-only, no DB write).

        Every entry the auth lookups publish carries its key's account as a
        tag, so this removes exactly those, through the cache's index, and
        leaves every other account's cached auth in place.
        """
        await self._cache.delete_tag(self._user_auth_tag(user_id))

    # -- key writes (invalidate auth caches) ---------------------------------

    async def update_key(
        self, user_id: str, *, require_existing: bool = False, **fields: Any
    ) -> None:
        """Delegate then invalidate auth caches."""
        await self._store.update_key(user_id, require_existing=require_existing, **fields)
        # Every cached auth entry of this user's keys carries the user's tag.
        await self.invalidate_user_auth_caches(user_id)

    async def revoke_key(
        self, user_id: str, *, hard_delete: bool = False, require_existing: bool = False
    ) -> None:
        """Delegate then invalidate auth caches."""
        await self._store.revoke_key(
            user_id, hard_delete=hard_delete, require_existing=require_existing
        )
        await self.invalidate_user_auth_caches(user_id)

    async def delete_account_key(
        self, account_id: str, key_prefix: str, *, new_key_daily_quota_usd: Decimal
    ) -> AccountKeyDeleteResult:
        """Evict the owner's cached identities as soon as the key change commits."""
        result = await self._store.delete_account_key(
            account_id, key_prefix, new_key_daily_quota_usd=new_key_daily_quota_usd
        )
        if result.key_owner is not None:
            # Revoked keys are still cached for audit attribution until removed.
            await self.invalidate_user_auth_caches(result.key_owner)
        return result

    async def rotate_key(
        self,
        account_id: str,
        key_prefix: str | None,
        *,
        new_key_hash: str,
        new_key_prefix: str,
        api_key_encrypted: str | None,
    ) -> Row | None:
        """Delegate then invalidate auth caches: the old key must stop at once."""
        rotated = await self._store.rotate_key(
            account_id,
            key_prefix,
            new_key_hash=new_key_hash,
            new_key_prefix=new_key_prefix,
            api_key_encrypted=api_key_encrypted,
        )
        await self.invalidate_user_auth_caches(account_id)
        return rotated

    # Budget and quota gates need the current counters and limits.
    get_key_spend = _forward(OperationalStore.get_key_spend)
    get_key_spend_amount = _forward(OperationalStore.get_key_spend_amount)
    count_active_keys = _forward(OperationalStore.count_active_keys)

    # Administrative suspensions and expiry changes must take effect at once.
    has_suspended_key = _forward(OperationalStore.has_suspended_key)
    has_expired_key = _forward(OperationalStore.has_expired_key)
    list_account_keys = _forward(OperationalStore.list_account_keys)

    async def create_project(
        self,
        *,
        project_id: str,
        user_id: str,
        name: str,
        description: str | None = None,
        budget_daily_usd: Decimal | float | None = None,
        budget_monthly_usd: Decimal | float | None = None,
        allowed_models: list[str] | None = None,
        max_concurrent_requests: int | None = None,
        budget_daily_amount: Decimal | None = None,
        budget_monthly_amount: Decimal | None = None,
        max_active_projects: int | None = None,
    ) -> Row:
        """Delegate, then invalidate auth caches."""
        row = await self._store.create_project(
            project_id=project_id,
            user_id=user_id,
            name=name,
            description=description,
            budget_daily_usd=budget_daily_usd,
            budget_monthly_usd=budget_monthly_usd,
            allowed_models=allowed_models,
            max_concurrent_requests=max_concurrent_requests,
            budget_daily_amount=budget_daily_amount,
            budget_monthly_amount=budget_monthly_amount,
            max_active_projects=max_active_projects,
        )
        await self.invalidate_user_auth_caches(user_id)
        return row

    list_projects = _forward(OperationalStore.list_projects)
    get_default_project = _forward(OperationalStore.get_default_project)
    get_project = _forward(OperationalStore.get_project)

    async def update_project(
        self, user_id: str, project_id: str, changes: dict[str, Any]
    ) -> Row | None:
        """Delegate, then invalidate auth caches."""
        row = await self._store.update_project(user_id, project_id, changes)
        await self.invalidate_user_auth_caches(user_id)
        return row

    async def archive_project(self, user_id: str, project_id: str) -> int:
        """Delegate, then invalidate auth caches."""
        revoked = await self._store.archive_project(user_id, project_id)
        await self.invalidate_user_auth_caches(user_id)
        return revoked

    get_project_spend = _forward(OperationalStore.get_project_spend)
    get_project_spend_amount = _forward(OperationalStore.get_project_spend_amount)
    get_account_budgets = _forward(OperationalStore.get_account_budgets)
    get_account_budget_amounts = _forward(OperationalStore.get_account_budget_amounts)

    # A change to the account's quota must take effect at once.
    get_account_quota = _forward(OperationalStore.get_account_quota)

    async def update_key_settings(
        self, account_id: str, key_prefix: str, changes: dict[str, Any]
    ) -> tuple[Row, Row] | None:
        """Delegate then invalidate auth caches: the limits ride the cached contexts."""
        changed = await self._store.update_key_settings(account_id, key_prefix, changes)
        if changed is not None and set(changes) - {"name"}:
            await self.invalidate_user_auth_caches(account_id)
        return changed

    # -- role quotas (invalidate auth caches on bulk write) ------------------

    count_active_keys_for_role = _forward(OperationalStore.count_active_keys_for_role)

    async def apply_role_quota(self, role: str, quota: Decimal) -> int:
        """Delegate then invalidate auth caches (quota_daily_cost_usd changed for all role rows)."""
        n = await self._store.apply_role_quota(role, quota)
        # Bulk write touches quota_daily_cost_usd on all keys for a role; clear
        # all per-key auth cache entries to prevent stale quota lookups.
        await self.invalidate_auth_caches()
        return n

    # -- pure pass-through (no caching, no invalidation) ---------------------

    get_user_by_email = _forward(OperationalStore.get_user_by_email)
    get_user_by_login_name = _forward(OperationalStore.get_user_by_login_name)
    create_user = _forward(OperationalStore.create_user)
    create_service_account = _forward(OperationalStore.create_service_account)
    get_or_create_setup_code = _forward(OperationalStore.get_or_create_setup_code)
    create_first_admin = _forward(OperationalStore.create_first_admin)
    list_user_activity_providers = _forward(OperationalStore.list_user_activity_providers)
    get_bulk_user_usage_totals = _forward(OperationalStore.get_bulk_user_usage_totals)
    list_users = _forward(OperationalStore.list_users)
    update_key_last_used = _forward(OperationalStore.update_key_last_used)

    async def create_key(
        self,
        *,
        key_hash: str,
        key_prefix: str,
        user_id: str,
        user_name: str | None = None,
        quota_daily_cost_usd: Decimal | float = 1000.0,
        quota_monthly_cost_usd: Decimal | float | None = None,
        quota_daily_cost_amount: Decimal | float | None = None,
        quota_monthly_cost_amount: Decimal | float | None = None,
        expires_at: datetime | None = None,
        notes: str | None = None,
        api_key_encrypted: str | None = None,
        metadata: str | None = None,
        account_id: str | None = None,
        inherit_account_quota: bool = False,
        name: str | None = None,
        max_active_keys: int | None = None,
        project_id: str | None = None,
    ) -> Row:
        """Delegate, then invalidate auth caches when the account quota may have moved.

        Without ``inherit_account_quota`` the given quota becomes the
        account's and is written to the user's other live keys, whose cached
        auth contexts would otherwise keep the old limit for their TTL.
        """
        row = await self._store.create_key(
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=user_id,
            user_name=user_name,
            quota_daily_cost_usd=quota_daily_cost_usd,
            quota_monthly_cost_usd=quota_monthly_cost_usd,
            quota_daily_cost_amount=quota_daily_cost_amount,
            quota_monthly_cost_amount=quota_monthly_cost_amount,
            expires_at=expires_at,
            notes=notes,
            api_key_encrypted=api_key_encrypted,
            metadata=metadata,
            account_id=account_id,
            inherit_account_quota=inherit_account_quota,
            name=name,
            max_active_keys=max_active_keys,
            project_id=project_id,
        )
        if not inherit_account_quota:
            await self.invalidate_user_auth_caches(user_id)
        return row

    check_active_key_exists = _forward(OperationalStore.check_active_key_exists)
    list_keys = _forward(OperationalStore.list_keys)
    get_key_detail = _forward(OperationalStore.get_key_detail)
    get_active_key_by_account = _forward(OperationalStore.get_active_key_by_account)

    # -- sessions (pass-through) ---------------------------------------------

    # Session creation checks the account against current database state.
    create_session = _forward(OperationalStore.create_session)
    touch_session = _forward(OperationalStore.touch_session)

    async def revoke_session(self, session_id: str) -> str | None:
        """Delegate, then forget the owning account's session liveness.

        Every account's, as before, only when the store cannot say whose the
        session was.
        """
        owner = await self._store.revoke_session(session_id)
        await self._forget_sessions(owner if isinstance(owner, str) else None)
        return owner

    async def delete_user_sessions(self, user_id: str) -> None:
        """Delegate, then forget the account's session liveness."""
        await self._store.delete_user_sessions(user_id)
        await self._forget_sessions(user_id)

    async def revoke_user_sessions(self, user_id: str, *, except_sid: str | None = None) -> int:
        """Delegate, then forget the account's session liveness."""
        revoked = await self._store.revoke_user_sessions(user_id, except_sid=except_sid)
        await self._forget_sessions(user_id)
        return revoked

    async def revoke_session_by_sid(self, user_id: str, sid: str) -> bool:
        """Delegate, then forget the account's session liveness."""
        revoked = await self._store.revoke_session_by_sid(user_id, sid)
        await self._forget_sessions(user_id)
        return revoked

    # -- user tags ---------------------------------------------------------------
    #
    # The tags of an account ride its cached auth contexts and its cached user
    # row, folded into its limits (``serving.user_tags``). A membership change
    # evicts that account's entries; a change to a tag's limits, or deleting
    # a tag, reaches every member at once, so it evicts every account's. Other
    # processes catch up within the entries' TTLs, as with any account change
    # made elsewhere. The automatic rule's run (``serving.admin.user_tag_detector``)
    # writes through its own connection and relies on those TTLs.

    async def _forget_tag_holders(self) -> None:
        await self.invalidate_auth_caches()
        await self._cache.delete_pattern("user:*")

    async def _forget_tag_holder(self, user_id: str) -> None:
        await self._cache.delete(self._user_key(user_id))
        await self.invalidate_user_auth_caches(user_id)

    list_user_tags = _forward(OperationalStore.list_user_tags)
    get_user_tag = _forward(OperationalStore.get_user_tag)

    # A new tag has no members to evict.
    create_user_tag = _forward(OperationalStore.create_user_tag)

    async def update_user_tag(self, name: str, fields: dict[str, Any]) -> Row | None:
        """Delegate then evict every account's entries: the tag's limits ride them."""
        row = await self._store.update_user_tag(name, fields)
        if row is not None and fields:
            await self._forget_tag_holders()
        return row

    async def delete_user_tag(self, name: str) -> bool:
        """Delegate then evict every account's entries."""
        deleted = await self._store.delete_user_tag(name)
        if deleted:
            await self._forget_tag_holders()
        return deleted

    list_user_tag_members = _forward(OperationalStore.list_user_tag_members)

    async def add_user_tag_members(
        self, name: str, user_ids: Sequence[str], *, assigned_by: str | None
    ) -> tuple[list[str], list[str]]:
        """Delegate then evict the entries of every account whose membership changed."""
        result = await self._store.add_user_tag_members(name, user_ids, assigned_by=assigned_by)
        for user_id in result[0]:
            await self._forget_tag_holder(user_id)
        return result

    async def remove_user_tag_member(
        self, name: str, user_id: str, *, removed_by: str | None
    ) -> str | None:
        """Delegate then evict the account's entries."""
        source = await self._store.remove_user_tag_member(name, user_id, removed_by=removed_by)
        if source is not None:
            await self._forget_tag_holder(user_id)
        return source

    get_user_tag_memberships = _forward(OperationalStore.get_user_tag_memberships)
    get_tags_for_users = _forward(OperationalStore.get_tags_for_users)
    preview_user_tag_members = _forward(OperationalStore.preview_user_tag_members)

    async def detect_user_tag_members(self, name: str) -> list[str] | None:
        """Delegate then evict the entries of every account that gained the tag."""
        added = await self._store.detect_user_tag_members(name)
        for user_id in added or ():
            await self._forget_tag_holder(user_id)
        return added

    # -- join codes (pass-through) ---------------------------------------------
    #
    # Nothing here is cached: a revoked code must stop at once, in every
    # process. An account a code makes is new, so no entry of it is stale.

    create_join_code = _forward(OperationalStore.create_join_code)
    list_join_codes = _forward(OperationalStore.list_join_codes)
    get_join_code = _forward(OperationalStore.get_join_code)
    revoke_join_code = _forward(OperationalStore.revoke_join_code)
    list_join_code_accounts = _forward(OperationalStore.list_join_code_accounts)

    # -- second factor (pass-through) ------------------------------------------
    #
    # Nothing here is cached. What a session has proved is asked on every
    # administrator request and must be true at that moment: a code just
    # given, or an authenticator just removed, counts on the next request in
    # every process, which a cache entry in this one could not promise.

    get_two_factor = _forward(OperationalStore.get_two_factor)
    set_pending_two_factor = _forward(OperationalStore.set_pending_two_factor)
    begin_two_factor_setup_attempt = _forward(OperationalStore.begin_two_factor_setup_attempt)
    cancel_pending_two_factor = _forward(OperationalStore.cancel_pending_two_factor)
    confirm_two_factor = _forward(OperationalStore.confirm_two_factor)
    begin_two_factor_attempt = _forward(OperationalStore.begin_two_factor_attempt)
    verify_session_two_factor = _forward(OperationalStore.verify_session_two_factor)
    replace_recovery_codes = _forward(OperationalStore.replace_recovery_codes)
    delete_two_factor = _forward(OperationalStore.delete_two_factor)
    get_session_two_factor = _forward(OperationalStore.get_session_two_factor)

    # -- browser sessions (pass-through) -------------------------------------

    create_browser_session = _forward(OperationalStore.create_browser_session)
    get_browser_session = _forward(OperationalStore.get_browser_session)
    rotate_browser_session = _forward(OperationalStore.rotate_browser_session)
    list_browser_session_accounts = _forward(OperationalStore.list_browser_session_accounts)

    async def attach_browser_session_account(
        self, browser_session_id: str, *, user_id: str, auth_session_id: str
    ) -> bool:
        """Delegate, then forget the account's session liveness (a replaced one is revoked)."""
        attached = await self._store.attach_browser_session_account(
            browser_session_id, user_id=user_id, auth_session_id=auth_session_id
        )
        await self._forget_sessions(user_id)
        return attached

    async def sign_in_to_browser_session(
        self,
        browser_session_id: str,
        *,
        user_id: str,
        auth_session_id: str,
        current_secret_hash: str,
        new_secret_hash: str,
        expires_at: datetime,
    ) -> BrowserSignIn:
        """Delegate, then forget the account's session liveness (a replaced one is revoked)."""
        outcome = await self._store.sign_in_to_browser_session(
            browser_session_id,
            user_id=user_id,
            auth_session_id=auth_session_id,
            current_secret_hash=current_secret_hash,
            new_secret_hash=new_secret_hash,
            expires_at=expires_at,
        )
        await self._forget_sessions(user_id)
        return outcome

    set_browser_session_active = _forward(OperationalStore.set_browser_session_active)

    async def detach_browser_session_account(self, browser_session_id: str, user_id: str) -> int:
        """Delegate, then forget the account's session liveness."""
        remaining = await self._store.detach_browser_session_account(browser_session_id, user_id)
        await self._forget_sessions(user_id)
        return remaining

    async def revoke_browser_session(self, browser_session_id: str) -> list[str]:
        """Delegate, then forget the session liveness of the accounts it signed out.

        Signing out of every account in one browser is any user's to ask for; it
        must not flush every other account's cached answers with them. Every
        account's, as before, only when the store cannot say whose they were.
        """
        accounts = await self._store.revoke_browser_session(browser_session_id)
        if isinstance(accounts, list) and all(isinstance(a, str) for a in accounts):
            for account in accounts:
                await self._forget_sessions(account)
        else:
            await self._forget_sessions()
        return accounts

    get_user_by_phone = _forward(OperationalStore.get_user_by_phone)
    create_phone_user = _forward(OperationalStore.create_phone_user)

    async def bind_user_phone(self, user_id: str, phone: str) -> bool:
        """Bind a verified phone atomically without replacing or merging identities."""
        bound = await self._store.bind_user_phone(user_id, phone)
        if bound:
            await self._cache.delete(self._user_key(user_id))
            await self.invalidate_user_auth_caches(user_id)
        return bound

    async def unbind_user_phone(self, user_id: str, phone: str, *, keep_last_sign_in: bool) -> str:
        """Remove *phone* from an account, optionally keeping its last way in."""
        outcome = await self._store.unbind_user_phone(
            user_id, phone, keep_last_sign_in=keep_last_sign_in
        )
        if outcome == PHONE_UNBOUND:
            await self._cache.delete(self._user_key(user_id))
            await self.invalidate_user_auth_caches(user_id)
        return outcome

    async def bind_user_email(self, user_id: str, email: str) -> bool:
        """Bind or update a verified email atomically without merging identities."""
        bound = await self._store.bind_user_email(user_id, email)
        if bound:
            # Nothing is cached by e-mail address; the user and auth entries
            # carry it.
            await self._cache.delete(self._user_key(user_id))
            await self.invalidate_user_auth_caches(user_id)
        return bound

    reserve_phone_code = _forward(OperationalStore.reserve_phone_code)
    activate_phone_code = _forward(OperationalStore.activate_phone_code)
    invalidate_phone_code = _forward(OperationalStore.invalidate_phone_code)
    consume_phone_code = _forward(OperationalStore.consume_phone_code)

    async def create_phone_session(self, **fields: Any) -> bool:
        """Issue a session, timestamp, and success event under an active-owner lock."""
        created = await self._store.create_phone_session(**fields)
        if created:
            await self._cache.delete(self._user_key(fields["user_id"]))
        return created

    record_phone_login_event = _forward(OperationalStore.record_phone_login_event)

    # -- single sign-on (never cached) ----------------------------------------

    get_user_identity = _forward(OperationalStore.get_user_identity)
    list_user_identities = _forward(OperationalStore.list_user_identities)

    async def link_user_identity(self, **fields: Any) -> str:
        """Link an identity to an active account; say why not when it cannot be.

        A link through an organization's provider makes the account a member,
        so the cached lookups of its keys are dropped: they carry no
        organization, and would be checked against none until they expire.
        """
        outcome = await self._store.link_user_identity(**fields)
        if outcome == LINKED:
            await self.invalidate_user_auth_caches(fields["user_id"])
            # A member has no password: the cached row may hold the one it had.
            await self._cache.delete(self._user_key(fields["user_id"]))
        return outcome

    touch_user_identity = _forward(OperationalStore.touch_user_identity)
    unlink_user_identity = _forward(OperationalStore.unlink_user_identity)
    create_sso_user = _forward(OperationalStore.create_sso_user)
    create_sso_flow = _forward(OperationalStore.create_sso_flow)
    consume_sso_flow = _forward(OperationalStore.consume_sso_flow)
    mark_sso_reauth_verified = _forward(OperationalStore.mark_sso_reauth_verified)
    consume_sso_reauth_proof = _forward(OperationalStore.consume_sso_reauth_proof)
    create_sso_pending_link = _forward(OperationalStore.create_sso_pending_link)
    get_sso_pending_link = _forward(OperationalStore.get_sso_pending_link)
    consume_sso_pending_link = _forward(OperationalStore.consume_sso_pending_link)
    delete_sso_pending_link = _forward(OperationalStore.delete_sso_pending_link)

    # -- organizations -------------------------------------------------------
    #
    # One answer here is cached: whether an account's organization is
    # suspended for it (get_suspended_organization). A change that reaches
    # that answer or what the auth lookups return (a member's status or role,
    # a limit, the name, the status of the organization) evicts the cached
    # entries it concerns, as the account writes above do.

    async def create_organization(self, **fields: Any) -> tuple[str, int]:
        """Create an organization with its SSO connections and their members."""
        result = await self._store.create_organization(**fields)
        if result[1]:
            # The new members' lookups now carry the organization's limits.
            await self.invalidate_auth_caches()
            await self._forget_new_members()
        return result

    async def _forget_new_members(self) -> None:
        """Evict every cached account row and session: a join ended some of them.

        An attach takes the password of the accounts it makes members and
        revokes their sessions, and the caller does not name them, so every
        row and every session's liveness goes, as every auth entry does beside
        it.
        """
        await self._cache.delete_pattern(self._user_key("*"))
        await self._forget_sessions()

    get_organization = _forward(OperationalStore.get_organization)
    list_organizations = _forward(OperationalStore.list_organizations)
    list_organization_names = _forward(OperationalStore.list_organization_names)

    async def rename_organization(self, organization_id: str, name: str, **fields: Any) -> str:
        """Give an organization another name, then evict the cached auth entries."""
        outcome = await self._store.rename_organization(organization_id, name, **fields)
        if outcome == UPDATED:
            # The lookup of each member's keys carries the name: a refusal at
            # the limit of the organization names it.
            await self.invalidate_auth_caches()
        return outcome

    async def set_organization_limit(
        self, organization_id: str, limit: str, **fields: Any
    ) -> tuple[str, Any, Any]:
        """Set or clear one of an organization's limits, then evict the cached auth entries."""
        result = await self._store.set_organization_limit(organization_id, limit, **fields)
        # A limit of the organization reaches every member; one eviction for
        # all of them costs each a lookup, which a change this rare can afford.
        await self.invalidate_auth_caches()
        return result

    async def set_organization_status(
        self, organization_id: str, status: str, **fields: Any
    ) -> str:
        """Suspend or restore an organization, then evict the cached auth entries."""
        outcome = await self._store.set_organization_status(organization_id, status, **fields)
        if outcome == UPDATED:
            # The lookup of each member's keys carries whether its organization
            # is suspended, and so does the cached answer for its account.
            await self.invalidate_auth_caches()
        return outcome

    async def get_suspended_organization(self, user_id: str, *, fresh: bool = False) -> Row | None:
        """The suspended organization that refuses an account, cached for 60 s.

        Asked on every request a session makes, so both answers are kept: an
        account in no organization, the usual one, then costs no read either.
        The entry is in the namespace of the auth lookups and carries the tag
        of the account, so it goes with them: on a suspend, a restore or a
        delete (:meth:`invalidate_auth_caches`), and on a change of the
        account's role, a removal or an attach
        (:meth:`invalidate_user_auth_caches`). *fresh* reads the store and
        leaves the cache alone: a sign-in must not start a session on an
        answer up to a minute old.
        """
        if fresh:
            return await self._store.get_suspended_organization(user_id, fresh=fresh)
        ck = self._suspended_organization_key(user_id)
        cached = await self._cache.get(ck)
        if cached is not None:
            return _snapshot(cached) or None
        gen_before = self._cache.current_generation()
        result = await self._store.get_suspended_organization(user_id, fresh=fresh)
        await self._cache.set_if_generation(
            ck,
            _snapshot(result) if result is not None else {},
            _USER_TTL,
            generation=gen_before,
            tags=(self._user_auth_tag(user_id),),
        )
        return result

    async def delete_organization(
        self, organization_id: str, **fields: Any
    ) -> tuple[str, dict[str, Any]]:
        """Delete an organization, then invalidate what its members had cached.

        The accounts the delete suspended, as a suspension does: their session
        answers. And, for every account, the cached account row and the cached
        auth entries: a member the delete did not suspend (a platform
        administrator, an account suspended before) has lookups that carry the
        organization, and an account row that carries the models the
        organization turned off for it. The store names only the accounts it
        suspended, so every row goes, as after an attach.
        """
        result = await self._store.delete_organization(organization_id, **fields)
        if result[0] == DELETED:
            for user_id in result[1].get("suspended_user_ids", ()):
                await self._forget_sessions(user_id)
            await self._cache.delete_pattern(self._user_key("*"))
            await self.invalidate_auth_caches()
        return result

    get_provider_organization = _forward(OperationalStore.get_provider_organization)

    async def attach_organization_connection(
        self, organization_id: str, provider_id: str, **fields: Any
    ) -> tuple[str, int]:
        """Attach a provider to an organization and make its accounts members."""
        result = await self._store.attach_organization_connection(
            organization_id, provider_id, **fields
        )
        if result[1]:
            await self.invalidate_auth_caches()
            await self._forget_new_members()
        return result

    detach_organization_connection = _forward(OperationalStore.detach_organization_connection)
    get_organization_membership = _forward(OperationalStore.get_organization_membership)
    list_organization_member_ids = _forward(OperationalStore.list_organization_member_ids)

    async def set_organization_member_role(
        self, organization_id: str, user_id: str, role: str, **fields: Any
    ) -> str:
        """Give a member the administrator role, or take it back, then evict its cached auth."""
        outcome = await self._store.set_organization_member_role(
            organization_id, user_id, role, **fields
        )
        if outcome == UPDATED:
            # The role decides the quota and the models the lookups carry: an
            # administrator has no limit and no model list from its
            # organization. The cached row of the account carries the list too.
            await self.invalidate_user_auth_caches(user_id)
            await self._cache.delete(self._user_key(user_id))
        return outcome

    async def remove_organization_member(
        self, organization_id: str, user_id: str, **fields: Any
    ) -> str:
        """Suspend a member's account, then invalidate it as a suspension does."""
        result = await self._store.remove_organization_member(organization_id, user_id, **fields)
        await self._cache.delete(self._user_key(user_id))
        await self._forget_sessions(user_id)
        await self.invalidate_user_auth_caches(user_id)
        return result

    async def restore_organization_member(
        self, organization_id: str, user_id: str, **fields: Any
    ) -> str:
        """Make a removed member active again, then invalidate its cached account."""
        result = await self._store.restore_organization_member(organization_id, user_id, **fields)
        await self._cache.delete(self._user_key(user_id))
        await self.invalidate_user_auth_caches(user_id)
        return result

    async def set_organization_member_limit(
        self, organization_id: str, user_id: str, **fields: Any
    ) -> tuple[str, Any, Any]:
        """Set or clear a member's monthly quota, then evict its keys' cached auth entries."""
        result = await self._store.set_organization_member_limit(organization_id, user_id, **fields)
        await self.invalidate_user_auth_caches(user_id)
        return result

    async def set_organization_member_models(
        self, organization_id: str, user_id: str, models: Any, **fields: Any
    ) -> tuple[str, list[str], list[str]]:
        """Replace the models that are off for a member, then evict what carries the old list.

        The cached lookups of its keys, and the cached row of the account,
        which the grant and the internal lookups read the list from.
        """
        result = await self._store.set_organization_member_models(
            organization_id, user_id, models, **fields
        )
        await self.invalidate_user_auth_caches(user_id)
        await self._cache.delete(self._user_key(user_id))
        return result

    async def revoke_organization_member_key(
        self, organization_id: str, user_id: str, key_id: int, **fields: Any
    ) -> tuple[str, str | None]:
        """Revoke one key of a member, then evict the cached lookups that would still pass it."""
        result = await self._store.revoke_organization_member_key(
            organization_id, user_id, key_id, **fields
        )
        await self.invalidate_user_auth_caches(user_id)
        if result[1] and result[1] != user_id:
            await self.invalidate_user_auth_caches(result[1])
        return result

    clear_organization_member_removal = _forward(OperationalStore.clear_organization_member_removal)
    get_organization_spend_scope = _forward(OperationalStore.get_organization_spend_scope)
    list_organization_administrators = _forward(OperationalStore.list_organization_administrators)
    get_organization_month_spend = _forward(OperationalStore.get_organization_month_spend)
    list_organization_members = _forward(OperationalStore.list_organization_members)
    get_organization_usage = _forward(OperationalStore.get_organization_usage)
    get_organization_request_volume = _forward(OperationalStore.get_organization_request_volume)
    list_organization_requests = _forward(OperationalStore.list_organization_requests)
    list_organization_audit = _forward(OperationalStore.list_organization_audit)

    # -- login events (pass-through) -----------------------------------------

    record_login_event = _forward(OperationalStore.record_login_event)
    purge_login_events_older_than = _forward(OperationalStore.purge_login_events_older_than)
    purge_login_events_for_user = _forward(OperationalStore.purge_login_events_for_user)

    # -- tokens (pass-through) -----------------------------------------------

    create_verification_token = _forward(OperationalStore.create_verification_token)
    get_verification_token = _forward(OperationalStore.get_verification_token)
    mark_verification_used = _forward(OperationalStore.mark_verification_used)

    async def mark_user_email_verified(self, user_id: str) -> None:
        """Delegate then invalidate user + auth caches so verification is visible immediately."""
        await self._store.mark_user_email_verified(user_id)
        await self._cache.delete(self._user_key(user_id))
        # email_verified is carried in the cached auth contexts of this user's
        # keys, every one of which carries the user's tag.
        await self.invalidate_user_auth_caches(user_id)

    delete_user_verification_tokens = _forward(OperationalStore.delete_user_verification_tokens)
    create_reset_token = _forward(OperationalStore.create_reset_token)
    get_reset_token = _forward(OperationalStore.get_reset_token)
    delete_user_reset_tokens = _forward(OperationalStore.delete_user_reset_tokens)

    async def set_user_password(
        self, user_id: str, password_hash: str, *, replacing: str | None = None
    ) -> bool:
        """Give an account a password unless it is SSO-only, then evict its cached row.

        Evicted when *replacing* was refused too: the cached row then holds a
        password the account no longer has.
        """
        try:
            return await self._store.set_user_password(user_id, password_hash, replacing=replacing)
        finally:
            await self._cache.delete(self._user_key(user_id))

    async def redeem_reset_token(
        self, token_hash: str, *, password_hash: str, unopened: bool = False
    ) -> ResetRedemption:
        """Delegate, then forget the reset account's cached user row and session liveness."""
        redemption = await self._store.redeem_reset_token(
            token_hash, password_hash=password_hash, unopened=unopened
        )
        if redemption.user_id is not None:
            await self._cache.delete(self._user_key(redemption.user_id))
            await self._forget_sessions(redemption.user_id)
        return redemption

    # -- identity authorization codes (never cached) -------------------------
    #
    # Single-use codes must not be served from a cache: a cached read would
    # answer "unused" for a code the database has already burned.

    create_identity_auth_code = _forward(OperationalStore.create_identity_auth_code)
    consume_identity_auth_code = _forward(OperationalStore.consume_identity_auth_code)

    # -- API key authorization codes (never cached) --------------------------
    #
    # Single-use for the same reason as identity codes: a cached "unused"
    # would let a code already exchanged create a second key.

    create_api_key_authorization_code = _forward(OperationalStore.create_api_key_authorization_code)
    consume_api_key_authorization_code = _forward(
        OperationalStore.consume_api_key_authorization_code
    )

    # -- application accounts (never cached) ---------------------------------

    application_account_user = _forward(OperationalStore.application_account_user)
    create_application_account = _forward(OperationalStore.create_application_account)
    unopened_application_account = _forward(OperationalStore.unopened_application_account)
    link_application_account = _forward(OperationalStore.link_application_account)
    unlink_application_account = _forward(OperationalStore.unlink_application_account)

    async def revoke_older_application_keys(
        self, *, user_id: str, application: str, newer_than: int, oldest: int = 0
    ) -> int:
        """Delegate then invalidate auth caches: a revoked key must stop at once."""
        revoked = await self._store.revoke_older_application_keys(
            user_id=user_id, application=application, newer_than=newer_than, oldest=oldest
        )
        if revoked:
            await self.invalidate_user_auth_caches(user_id)
        return revoked

    # -- inference grants (never cached) -------------------------------------
    #
    # A grant's whole job is to stop authorizing the moment it is revoked or
    # expires. A cached read would answer "live" for a capability the database
    # has already withdrawn, which is the one wrong answer this table exists to
    # prevent.

    get_quota_context_for_user = _forward(OperationalStore.get_quota_context_for_user)
    upsert_agent_grant = _forward(OperationalStore.upsert_agent_grant)
    get_agent_grant = _forward(OperationalStore.get_agent_grant)
    renew_agent_grant = _forward(OperationalStore.renew_agent_grant)
    revoke_agent_grant = _forward(OperationalStore.revoke_agent_grant)

    # -- audit (pass-through) ------------------------------------------------

    log_admin_action = _forward(OperationalStore.log_admin_action)
    list_audit_log = _forward(OperationalStore.list_audit_log)
    list_audit_actions = _forward(OperationalStore.list_audit_actions)

    # -- preferences (pass-through) ------------------------------------------

    get_user_preferences = _forward(OperationalStore.get_user_preferences)

    async def _invalidate_preferences(self, user_id: str) -> None:
        # The auth contexts carry preferences (disabled models), so every
        # preference write drops this user's along with the user row -- and
        # only this user's: saving a layout must not flush everyone's auth.
        await self._cache.delete(self._user_key(user_id))
        await self.invalidate_user_auth_caches(user_id)

    async def set_user_preference(self, user_id: str, key: str, value: Any) -> bool:
        """Delegate then invalidate user and auth caches."""
        found = await self._store.set_user_preference(user_id, key, value)
        await self._invalidate_preferences(user_id)
        return found

    async def set_user_preference_if_newer(
        self,
        user_id: str,
        key: str,
        value: dict[str, Any],
        chosen_at: datetime,
    ) -> dict[str, Any] | None:
        """Delegate then invalidate user and auth caches."""
        stored = await self._store.set_user_preference_if_newer(user_id, key, value, chosen_at)
        await self._invalidate_preferences(user_id)
        return stored

    get_user_avatar = _forward(OperationalStore.get_user_avatar)
    set_user_avatar = _forward(OperationalStore.set_user_avatar)

    # -- signup domain allowlist (pass-through) ------------------------------

    list_signup_allowed_domains = _forward(OperationalStore.list_signup_allowed_domains)
    add_signup_allowed_domain = _forward(OperationalStore.add_signup_allowed_domain)
    remove_signup_allowed_domain = _forward(OperationalStore.remove_signup_allowed_domain)
    signup_allowlist_is_empty = _forward(OperationalStore.signup_allowlist_is_empty)
    is_signup_domain_allowed = _forward(OperationalStore.is_signup_domain_allowed)

    # -- site settings (pass-through) -----------------------------------------

    get_setting = _forward(OperationalStore.get_setting)
    set_setting = _forward(OperationalStore.set_setting)
    set_settings = _forward(OperationalStore.set_settings)
    delete_setting = _forward(OperationalStore.delete_setting)
    compare_and_set_setting = _forward(OperationalStore.compare_and_set_setting)
    insert_setting_within_limits = _forward(OperationalStore.insert_setting_within_limits)
    list_settings = _forward(OperationalStore.list_settings)
    get_model_visibility_override = _forward(OperationalStore.get_model_visibility_override)
    set_model_visibility_override = _forward(OperationalStore.set_model_visibility_override)
    delete_model_visibility_override = _forward(OperationalStore.delete_model_visibility_override)
    list_model_visibility_overrides = _forward(OperationalStore.list_model_visibility_overrides)
    list_disabled_providers = _forward(OperationalStore.list_disabled_providers)
    set_provider_disabled = _forward(OperationalStore.set_provider_disabled)
    clear_provider_disabled = _forward(OperationalStore.clear_provider_disabled)
    get_model_concurrency_exemption = _forward(OperationalStore.get_model_concurrency_exemption)
    set_model_concurrency_exemption = _forward(OperationalStore.set_model_concurrency_exemption)
    delete_model_concurrency_exemption = _forward(
        OperationalStore.delete_model_concurrency_exemption
    )
    list_model_concurrency_exemptions = _forward(OperationalStore.list_model_concurrency_exemptions)
    list_weight_overrides_for_model = _forward(OperationalStore.list_weight_overrides_for_model)
    list_all_weight_overrides = _forward(OperationalStore.list_all_weight_overrides)
    upsert_weight_override = _forward(OperationalStore.upsert_weight_override)
    delete_weight_override = _forward(OperationalStore.delete_weight_override)
    list_route_capability_overrides_for_model = _forward(
        OperationalStore.list_route_capability_overrides_for_model
    )
    list_all_route_capability_overrides = _forward(
        OperationalStore.list_all_route_capability_overrides
    )
    upsert_route_capability_override = _forward(OperationalStore.upsert_route_capability_override)
    delete_route_capability_override = _forward(OperationalStore.delete_route_capability_override)
    list_provider_route_configs_for_model = _forward(
        OperationalStore.list_provider_route_configs_for_model
    )
    list_all_provider_route_configs = _forward(OperationalStore.list_all_provider_route_configs)
    upsert_provider_route_config = _forward(OperationalStore.upsert_provider_route_config)
    delete_provider_route_config = _forward(OperationalStore.delete_provider_route_config)
    list_provider_route_candidates_for_model = _forward(
        OperationalStore.list_provider_route_candidates_for_model
    )
    list_all_provider_route_candidates = _forward(
        OperationalStore.list_all_provider_route_candidates
    )
    upsert_provider_route_candidate = _forward(OperationalStore.upsert_provider_route_candidate)
    update_provider_route_candidate = _forward(OperationalStore.update_provider_route_candidate)
    list_all_provider_route_states = _forward(OperationalStore.list_all_provider_route_states)
    list_provider_route_states_for_model = _forward(
        OperationalStore.list_provider_route_states_for_model
    )
    list_all_provider_route_batch_policies = _forward(
        OperationalStore.list_all_provider_route_batch_policies
    )
    set_provider_route_batch_policy = _forward(OperationalStore.set_provider_route_batch_policy)
    set_provider_route_state = _forward(OperationalStore.set_provider_route_state)
    delete_provider_route_candidate = _forward(OperationalStore.delete_provider_route_candidate)
    delete_provider_route_candidate_with_config = _forward(
        OperationalStore.delete_provider_route_candidate_with_config
    )
    delete_runtime_model_state = _forward(OperationalStore.delete_runtime_model_state)
    insert_routewise_probe_sample = _forward(OperationalStore.insert_routewise_probe_sample)
    list_routewise_probe_samples = _forward(OperationalStore.list_routewise_probe_samples)
    try_acquire_routewise_probe_lease = _forward(OperationalStore.try_acquire_routewise_probe_lease)

    # -- cost counters (pass-through) ----------------------------------------

    increment_user_cost_amount = _forward(OperationalStore.increment_user_cost_amount)
    get_user_cost_today_amount = _forward(OperationalStore.get_user_cost_today_amount)
    get_user_cost_month_amount = _forward(OperationalStore.get_user_cost_month_amount)
    increment_user_cost = _forward(OperationalStore.increment_user_cost)

    def shared_spend_root(self) -> Any:
        """The wrapped store's shared spend root, or None when it has none.

        Explicit rather than a general pass-through: the shared accounting
        must reach the same store (and ledger) through this proxy as through
        the store itself, and fail closed when the wrapped store has none.
        """
        root_of = getattr(self._store, "shared_spend_root", None)
        return root_of() if callable(root_of) else None

    @property
    def atomic_cost_increments(self) -> bool:  # type: ignore[override]
        """Whatever the wrapped store applies its batches as."""
        return getattr(self._store, "atomic_cost_increments", False) is True

    increment_user_costs = _forward(OperationalStore.increment_user_costs)
    get_user_cost_today = _forward(OperationalStore.get_user_cost_today)
    get_user_cost_period = _forward(OperationalStore.get_user_cost_period)

    # Cache hits here would delay alerts when users cross their daily cap.
    query_users_at_daily_quota = _forward(OperationalStore.query_users_at_daily_quota)
    get_batch_usage_amount = _forward(OperationalStore.get_batch_usage_amount)
    get_batch_usage = _forward(OperationalStore.get_batch_usage)
    get_user_cost_history = _forward(OperationalStore.get_user_cost_history)
    get_bulk_user_cost_history = _forward(OperationalStore.get_bulk_user_cost_history)
    get_users_summary = _forward(OperationalStore.get_users_summary)

    # -- provider api keys (pass-through) ------------------------------------

    add_provider_key = _forward(OperationalStore.add_provider_key)
    list_provider_definitions = _forward(OperationalStore.list_provider_definitions)
    get_provider_definition = _forward(OperationalStore.get_provider_definition)
    upsert_provider_definition = _forward(OperationalStore.upsert_provider_definition)
    update_provider_definition = _forward(OperationalStore.update_provider_definition)
    delete_provider_definition = _forward(OperationalStore.delete_provider_definition)
    delete_provider_keys_for_provider = _forward(OperationalStore.delete_provider_keys_for_provider)
    list_provider_keys = _forward(OperationalStore.list_provider_keys)
    list_provider_keys_full = _forward(OperationalStore.list_provider_keys_full)
    list_provider_key_values = _forward(OperationalStore.list_provider_key_values)
    list_provider_key_min_roles = _forward(OperationalStore.list_provider_key_min_roles)
    get_provider_key_full = _forward(OperationalStore.get_provider_key_full)
    get_provider_key_min_role = _forward(OperationalStore.get_provider_key_min_role)
    set_provider_key_min_role = _forward(OperationalStore.set_provider_key_min_role)
    set_provider_key_status = _forward(OperationalStore.set_provider_key_status)
    delete_provider_key = _forward(OperationalStore.delete_provider_key)
    disable_provider_env_key = _forward(OperationalStore.disable_provider_env_key)
    list_disabled_provider_env_key_hashes = _forward(
        OperationalStore.list_disabled_provider_env_key_hashes
    )
    list_removed_provider_env_key_hashes = _forward(
        OperationalStore.list_removed_provider_env_key_hashes
    )
    list_disabled_provider_env_keys = _forward(OperationalStore.list_disabled_provider_env_keys)
    enable_provider_env_key = _forward(OperationalStore.enable_provider_env_key)
    set_provider_env_key_min_role = _forward(OperationalStore.set_provider_env_key_min_role)
    list_provider_env_key_min_roles = _forward(OperationalStore.list_provider_env_key_min_roles)
    list_provider_env_key_reservations = _forward(
        OperationalStore.list_provider_env_key_reservations
    )
    list_all_disabled_provider_env_keys = _forward(
        OperationalStore.list_all_disabled_provider_env_keys
    )
    list_all_provider_env_key_reservations = _forward(
        OperationalStore.list_all_provider_env_key_reservations
    )


__all__ = ["CachedOperationalStore"]
