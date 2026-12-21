"""Pluggable caching layer for OperationalStore.

CachedOperationalStore wraps any OperationalStore and caches hot-path reads
behind a CacheBackend interface. The backend interface and the default
in-memory implementation live in :mod:`serving.storage.cache_backend`.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from .base import (
    CostIncrement,
    OperationalStore,
    ProviderDefinitionRow,
    ProviderKeyRow,
    ResetRedemption,
    Row,
)
from .cache_backend import CacheBackend, _snapshot
from .organizations import DELETED, UPDATED
from .phone_auth import PHONE_UNBOUND
from .sso import LINKED

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from decimal import Decimal
    from typing import Literal

    from serving.audit import AuditActor, AuditTarget

    from .base import AccountKeyDeleteResult, BrowserSignIn, PromotionTrigger, SignupConsent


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


class CachedOperationalStore(OperationalStore):
    """Transparent caching proxy over any OperationalStore.

    Cached reads:
        - get_auth_context_by_key_hash  (30 s)
        - get_auth_context_lightweight  (30 s)
        - get_key_owner_for_audit       (30 s)
        - get_user_by_id                (60 s)
        - session_is_live               (20 s)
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

    Everything else passes straight through.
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

    async def initialize(self) -> None:
        """Delegate to wrapped store."""
        await self._store.initialize()

    async def cleanup(self) -> None:
        """Delegate to wrapped store."""
        await self._store.cleanup()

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

    async def get_auth_context_with_spend(self, key_hash: str) -> Row | None:
        """Delegate to wrapped store — deliberately not cached.

        The merged row (issue #185) carries the ``user_daily_cost`` spend the
        quota gate reads on every request; caching it would stale the gate by
        the auth TTL. One round-trip is also what the identity cache saves on
        the miss path, so there is nothing left for a cache to buy here.
        """
        return await self._store.get_auth_context_with_spend(key_hash)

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

    async def update_user_fields(self, user_id: str, **fields: Any) -> None:
        """Delegate then invalidate user cache (and auth caches if role/status changed)."""
        await self._store.update_user_fields(user_id, **fields)
        await self._cache.delete(self._user_key(user_id))
        if fields.keys() & {"role", "status"}:
            await self.invalidate_user_auth_caches(user_id)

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

    async def suspend_user(self, user_id: str, **fields: Any) -> None:
        """Delegate then invalidate the user, its sessions and its keys' auth entries."""
        await self._store.suspend_user(user_id, **fields)
        await self._cache.delete(self._user_key(user_id))
        await self._forget_sessions(user_id)
        await self.invalidate_user_auth_caches(user_id)

    async def update_user_last_login(self, user_id: str) -> None:
        """Delegate then invalidate user cache."""
        await self._store.update_user_last_login(user_id)
        await self._cache.delete(self._user_key(user_id))

    async def record_research_consent(self, user_id: str) -> datetime | None:
        """Delegate then invalidate user cache."""
        consented_at = await self._store.record_research_consent(user_id)
        await self._cache.delete(self._user_key(user_id))
        return consented_at

    async def get_research_consent_at(self, user_id: str) -> datetime | None:
        """Delegate, uncached: it is the read that corrects a cached row."""
        return await self._store.get_research_consent_at(user_id)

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

    async def approve_user(self, user_id: str, *, admin_id: str, note: str | None = None) -> None:
        """Delegate then invalidate user + auth caches."""
        await self._store.approve_user(user_id, admin_id=admin_id, note=note)
        await self._cache.delete(self._user_key(user_id))
        # These two move ``users.status``, so they invalidate the auth
        # namespace like every other status write. It used to be enough to drop
        # the user entry, because the auth lookups filter on an active user and
        # a pending one was therefore never cached at all. That stopped being
        # true with ``get_key_owner_for_audit``, which caches a row whatever
        # state the account is in -- so without this a decision leaves rejection
        # rows labelled ``user_pending_approval`` for the rest of the TTL.
        await self.invalidate_user_auth_caches(user_id)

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

    async def reject_user(self, user_id: str, *, admin_id: str, reason: str) -> None:
        """Delegate then invalidate user + auth caches."""
        await self._store.reject_user(user_id, admin_id=admin_id, reason=reason)
        await self._cache.delete(self._user_key(user_id))
        # Same reason as approve_user above.
        await self.invalidate_user_auth_caches(user_id)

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

    async def update_key(self, user_id: str, **fields: Any) -> None:
        """Delegate then invalidate auth caches."""
        await self._store.update_key(user_id, **fields)
        # Every cached auth entry of this user's keys carries the user's tag.
        await self.invalidate_user_auth_caches(user_id)

    async def revoke_key(self, user_id: str, *, hard_delete: bool = False) -> None:
        """Delegate then invalidate auth caches."""
        await self._store.revoke_key(user_id, hard_delete=hard_delete)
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

    async def get_key_spend(self, key_id: int) -> tuple[float, float]:
        """Delegate to wrapped store — never cached, a budget gate reads it."""
        return await self._store.get_key_spend(key_id)

    async def get_key_spend_amount(self, key_id: int) -> tuple[Decimal, Decimal]:
        """Delegate to wrapped store — never cached, a budget gate reads it."""
        return await self._store.get_key_spend_amount(key_id)

    async def count_active_keys(self, user_id: str) -> int:
        """Delegate to wrapped store."""
        return await self._store.count_active_keys(user_id)

    async def has_suspended_key(self, user_id: str) -> bool:
        """Delegate to wrapped store, uncached: an administrator's suspension holds at once."""
        return await self._store.has_suspended_key(user_id)

    async def has_expired_key(self, user_id: str) -> bool:
        """Delegate to wrapped store, uncached: an administrator's expiry holds at once."""
        return await self._store.has_expired_key(user_id)

    async def list_account_keys(self, account_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_account_keys(account_id)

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
        )
        await self.invalidate_auth_caches()
        return row

    async def list_projects(self, user_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_projects(user_id)

    async def get_default_project(self, user_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_default_project(user_id)

    async def get_project(self, user_id: str, project_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_project(user_id, project_id)

    async def update_project(
        self, user_id: str, project_id: str, changes: dict[str, Any]
    ) -> Row | None:
        """Delegate, then invalidate auth caches."""
        row = await self._store.update_project(user_id, project_id, changes)
        await self.invalidate_auth_caches()
        return row

    async def archive_project(self, user_id: str, project_id: str) -> int:
        """Delegate, then invalidate auth caches."""
        revoked = await self._store.archive_project(user_id, project_id)
        await self.invalidate_auth_caches()
        return revoked

    async def get_project_spend(self, project_id: str) -> tuple[float, float]:
        """Delegate to wrapped store."""
        return await self._store.get_project_spend(project_id)

    async def get_project_spend_amount(self, project_id: str) -> tuple[Decimal, Decimal]:
        """Delegate to wrapped store."""
        return await self._store.get_project_spend_amount(project_id)

    async def count_project_keys(self, project_id: str) -> int:
        """Delegate to wrapped store."""
        return await self._store.count_project_keys(project_id)

    async def get_account_budgets(self, user_id: str) -> tuple[float, float | None]:
        """Delegate to wrapped store."""
        return await self._store.get_account_budgets(user_id)

    async def get_account_budget_amounts(self, user_id: str) -> tuple[Decimal, Decimal | None]:
        """Delegate to wrapped store."""
        return await self._store.get_account_budget_amounts(user_id)

    async def get_account_quota(self, user_id: str) -> Row | None:
        """Delegate to wrapped store; never cached, so a changed quota holds at once."""
        return await self._store.get_account_quota(user_id)

    async def update_key_settings(
        self, account_id: str, key_prefix: str, changes: dict[str, Any]
    ) -> tuple[Row, Row] | None:
        """Delegate then invalidate auth caches: the limits ride the cached contexts."""
        changed = await self._store.update_key_settings(account_id, key_prefix, changes)
        if changed is not None and set(changes) - {"name"}:
            await self.invalidate_user_auth_caches(account_id)
        return changed

    # -- role quotas (invalidate auth caches on bulk write) ------------------

    async def count_active_keys_for_role(self, role: str) -> tuple[int, int]:
        """Delegate to wrapped store."""
        return await self._store.count_active_keys_for_role(role)

    async def apply_role_quota(self, role: str, quota: Decimal) -> int:
        """Delegate then invalidate auth caches (quota_daily_cost_usd changed for all role rows)."""
        n = await self._store.apply_role_quota(role, quota)
        # Bulk write touches quota_daily_cost_usd on all keys for a role; clear
        # all per-key auth cache entries to prevent stale quota lookups.
        await self.invalidate_auth_caches()
        return n

    # -- pure pass-through (no caching, no invalidation) ---------------------

    async def get_user_by_email(self, email: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_user_by_email(email)

    async def get_user_by_login_name(self, login_name: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_user_by_login_name(login_name)

    async def create_user(
        self,
        *,
        user_id: str,
        email: str | None,
        password_hash: str,
        user_name: str | None = None,
        email_verified: bool = False,
        status: str = "active",
        signup_reason: str | None = None,
        login_name: str | None = None,
        is_service_account: bool = False,
        signup_consent: SignupConsent | None = None,
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.create_user(
            user_id=user_id,
            email=email,
            password_hash=password_hash,
            user_name=user_name,
            email_verified=email_verified,
            status=status,
            signup_reason=signup_reason,
            login_name=login_name,
            is_service_account=is_service_account,
            signup_consent=signup_consent,
        )

    async def create_service_account(
        self,
        *,
        user_id: str,
        login_name: str,
        password_hash: str,
        user_name: str,
        role: str,
        key_hash: str,
        key_prefix: str,
        quota_daily_cost_usd: Decimal | float = 1000.0,
        quota_monthly_cost_usd: Decimal | float | None = None,
        quota_daily_cost_amount: Decimal | float | None = None,
        quota_monthly_cost_amount: Decimal | float | None = None,
        expires_at: datetime | None = None,
        notes: str | None = None,
    ) -> Row:
        """Delegate to wrapped store (a new account has nothing cached to invalidate)."""
        return await self._store.create_service_account(
            user_id=user_id,
            login_name=login_name,
            password_hash=password_hash,
            user_name=user_name,
            role=role,
            key_hash=key_hash,
            key_prefix=key_prefix,
            quota_daily_cost_usd=quota_daily_cost_usd,
            quota_monthly_cost_usd=quota_monthly_cost_usd,
            quota_daily_cost_amount=quota_daily_cost_amount,
            quota_monthly_cost_amount=quota_monthly_cost_amount,
            expires_at=expires_at,
            notes=notes,
        )

    async def get_or_create_setup_code(
        self,
        *,
        marker_key: str,
        code_key: str,
        completed_at: str,
        candidate_code: str,
    ) -> str | None:
        """Delegate to wrapped store."""
        return await self._store.get_or_create_setup_code(
            marker_key=marker_key,
            code_key=code_key,
            completed_at=completed_at,
            candidate_code=candidate_code,
        )

    async def create_first_admin(
        self,
        *,
        user_id: str,
        login_name: str,
        password_hash: str,
        user_name: str,
        marker_key: str,
        marker_value: str,
        code_key: str,
        actor: AuditActor | None = None,
    ) -> bool:
        """Delegate to wrapped store (a new user id has nothing cached)."""
        return await self._store.create_first_admin(
            user_id=user_id,
            login_name=login_name,
            password_hash=password_hash,
            user_name=user_name,
            marker_key=marker_key,
            marker_value=marker_value,
            code_key=code_key,
            actor=actor,
        )

    async def list_user_activity_providers(self, *, days: int = 30) -> list[str]:
        """Delegate to wrapped store."""
        return await self._store.list_user_activity_providers(days=days)

    async def get_bulk_user_usage_totals(self, user_ids: list[str]) -> dict[str, Row]:
        """Delegate to wrapped store."""
        return await self._store.get_bulk_user_usage_totals(user_ids)

    async def list_users(
        self,
        *,
        status: str | None = None,
        search: str | None = None,
        sort_by: Literal[
            "created",
            "cost_today",
            "cost_month",
            "cost_alltime",
            "last_login",
            "requests",
            "tokens",
        ] = "created",
        limit: int = 100,
        offset: int = 0,
        min_cost_today: Decimal | None = None,
        min_cost_month: Decimal | None = None,
        quota_state: Literal["near", "over", "custom", "default"] | None = None,
        provider: str | None = None,
        active_within_hours: int | None = None,
        anomaly: bool | None = None,
        include_usage_totals: bool = True,
        organization_id: str | None = None,
        tag: str | None = None,
        role: str | None = None,
        service_account: bool | None = None,
    ) -> tuple[int, list[Row], Row]:
        """Delegate to wrapped store."""
        return await self._store.list_users(
            status=status,
            search=search,
            sort_by=sort_by,
            limit=limit,
            offset=offset,
            min_cost_today=min_cost_today,
            min_cost_month=min_cost_month,
            quota_state=quota_state,
            provider=provider,
            active_within_hours=active_within_hours,
            anomaly=anomaly,
            include_usage_totals=include_usage_totals,
            organization_id=organization_id,
            tag=tag,
            role=role,
            service_account=service_account,
        )

    async def update_key_last_used(self, key_id: int) -> None:
        """Delegate to wrapped store (fire-and-forget, not worth caching)."""
        await self._store.update_key_last_used(key_id)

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

    async def check_active_key_exists(self, user_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.check_active_key_exists(user_id)

    async def list_keys(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """Delegate to wrapped store."""
        return await self._store.list_keys(status=status, limit=limit, offset=offset)

    async def get_key_detail(self, user_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_key_detail(user_id)

    async def get_active_key_by_account(self, account_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_active_key_by_account(account_id)

    # -- sessions (pass-through) ---------------------------------------------

    async def create_session(
        self,
        *,
        session_id: str,
        user_id: str,
        refresh_token_hash: str,
        jti: str,
        sid: str,
        expires_at: datetime,
        password_hash: str | None = None,
    ) -> bool:
        """Delegate to wrapped store, which reads the account it checks uncached."""
        return await self._store.create_session(
            session_id=session_id,
            user_id=user_id,
            refresh_token_hash=refresh_token_hash,
            jti=jti,
            sid=sid,
            expires_at=expires_at,
            password_hash=password_hash,
        )

    async def rotate_session(
        self, session_id: str, *, new_refresh_token_hash: str, new_jti: str
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.rotate_session(
            session_id, new_refresh_token_hash=new_refresh_token_hash, new_jti=new_jti
        )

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

    async def list_user_tags(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_user_tags()

    async def get_user_tag(self, name: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_user_tag(name)

    async def create_user_tag(self, name: str, fields: dict[str, Any]) -> Row | None:
        """Delegate to wrapped store: a new tag has no members to evict."""
        return await self._store.create_user_tag(name, fields)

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

    async def list_user_tag_members(
        self,
        name: str,
        *,
        sources: Sequence[str] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """Delegate to wrapped store."""
        return await self._store.list_user_tag_members(
            name, sources=sources, limit=limit, offset=offset
        )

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

    async def get_user_tag_memberships(self, user_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.get_user_tag_memberships(user_id)

    async def get_tags_for_users(self, user_ids: Sequence[str]) -> dict[str, list[str]]:
        """Delegate to wrapped store."""
        return await self._store.get_tags_for_users(user_ids)

    async def preview_user_tag_members(
        self, name: str, *, window_hours: int, min_active_hours: int, limit: int = 200
    ) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.preview_user_tag_members(
            name, window_hours=window_hours, min_active_hours=min_active_hours, limit=limit
        )

    async def detect_user_tag_members(self, name: str) -> list[str] | None:
        """Delegate then evict the entries of every account that gained the tag."""
        added = await self._store.detect_user_tag_members(name)
        for user_id in added or ():
            await self._forget_tag_holder(user_id)
        return added

    # -- second factor (pass-through) ------------------------------------------
    #
    # Nothing here is cached. What a session has proved is asked on every
    # administrator request and must be true at that moment: a code just
    # given, or an authenticator just removed, counts on the next request in
    # every process, which a cache entry in this one could not promise.

    async def get_two_factor(self, user_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_two_factor(user_id)

    async def set_pending_two_factor(
        self,
        user_id: str,
        pending_secret_encrypted: str,
        *,
        sid: str,
        ttl_seconds: int,
        attempts: int,
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.set_pending_two_factor(
            user_id, pending_secret_encrypted, sid=sid, ttl_seconds=ttl_seconds, attempts=attempts
        )

    async def begin_two_factor_setup_attempt(self, user_id: str, sid: str) -> str | None:
        """Delegate to wrapped store."""
        return await self._store.begin_two_factor_setup_attempt(user_id, sid)

    async def cancel_pending_two_factor(self, user_id: str, sid: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.cancel_pending_two_factor(user_id, sid)

    async def confirm_two_factor(
        self,
        user_id: str,
        *,
        pending_secret_encrypted: str,
        step: int,
        recovery_code_hashes: Sequence[str],
        sid: str,
        environment: str,
    ) -> bool:
        """Delegate to wrapped store."""
        return await self._store.confirm_two_factor(
            user_id,
            pending_secret_encrypted=pending_secret_encrypted,
            step=step,
            recovery_code_hashes=recovery_code_hashes,
            sid=sid,
            environment=environment,
        )

    async def begin_two_factor_attempt(
        self, user_id: str, *, lock_every: int, lock_seconds: int, max_lock_seconds: int
    ) -> datetime | None:
        """Delegate to wrapped store."""
        return await self._store.begin_two_factor_attempt(
            user_id,
            lock_every=lock_every,
            lock_seconds=lock_seconds,
            max_lock_seconds=max_lock_seconds,
        )

    async def verify_session_two_factor(
        self,
        user_id: str,
        sid: str,
        environment: str,
        *,
        secret_encrypted: str | None = None,
        step: int | None = None,
        recovery_code_hash: str | None = None,
    ) -> str:
        """Delegate to wrapped store."""
        return await self._store.verify_session_two_factor(
            user_id,
            sid,
            environment,
            secret_encrypted=secret_encrypted,
            step=step,
            recovery_code_hash=recovery_code_hash,
        )

    async def replace_recovery_codes(self, user_id: str, code_hashes: Sequence[str]) -> bool:
        """Delegate to wrapped store."""
        return await self._store.replace_recovery_codes(user_id, code_hashes)

    async def delete_two_factor(self, user_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_two_factor(user_id)

    async def get_session_two_factor(self, user_id: str, sid: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_session_two_factor(user_id, sid)

    # -- browser sessions (pass-through) -------------------------------------

    async def create_browser_session(
        self, *, browser_session_id: str, secret_hash: str, expires_at: datetime
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.create_browser_session(
            browser_session_id=browser_session_id, secret_hash=secret_hash, expires_at=expires_at
        )

    async def get_browser_session(self, secret_hash: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_browser_session(secret_hash)

    async def rotate_browser_session(
        self,
        browser_session_id: str,
        *,
        current_secret_hash: str,
        new_secret_hash: str,
        expires_at: datetime | None = None,
    ) -> bool:
        """Delegate to wrapped store."""
        return await self._store.rotate_browser_session(
            browser_session_id,
            current_secret_hash=current_secret_hash,
            new_secret_hash=new_secret_hash,
            expires_at=expires_at,
        )

    async def list_browser_session_accounts(self, browser_session_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_browser_session_accounts(browser_session_id)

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

    async def set_browser_session_active(
        self, browser_session_id: str, user_id: str | None
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.set_browser_session_active(browser_session_id, user_id)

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

    async def get_user_by_phone(self, phone: str) -> Row | None:
        """Fetch an account by its canonical phone number."""
        return await self._store.get_user_by_phone(phone)

    async def create_phone_user(self, **fields: Any) -> bool:
        """Create a verified phone-only identity, refusing duplicate identifiers."""
        return await self._store.create_phone_user(**fields)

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

    async def reserve_phone_code(self, **fields: Any) -> int:
        """Reserve a send within shared quotas and install an inactive challenge."""
        return await self._store.reserve_phone_code(**fields)

    async def activate_phone_code(self, challenge_id: str) -> bool:
        """Activate only the challenge acknowledged by the SMS provider."""
        return await self._store.activate_phone_code(challenge_id)

    async def invalidate_phone_code(self, challenge_id: str) -> None:
        """Remove a failed delivery without removing another concurrent challenge."""
        return await self._store.invalidate_phone_code(challenge_id)

    async def consume_phone_code(self, **fields: Any) -> str:
        """Record bounded attempts and atomically consume a matching challenge once."""
        return await self._store.consume_phone_code(**fields)

    async def create_phone_session(self, **fields: Any) -> bool:
        """Issue a session, timestamp, and success event under an active-owner lock."""
        created = await self._store.create_phone_session(**fields)
        if created:
            await self._cache.delete(self._user_key(fields["user_id"]))
        return created

    async def record_phone_login_event(self, **fields: Any) -> None:
        """Record phone login outcomes without fabricating an email."""
        await self._store.record_phone_login_event(**fields)

    # -- single sign-on (never cached) ----------------------------------------

    async def get_user_identity(self, issuer: str, subject: str) -> Row | None:
        """Fetch the identity an identity provider vouches for, if it is linked."""
        return await self._store.get_user_identity(issuer, subject)

    async def list_user_identities(self, user_id: str) -> list[Row]:
        """List an account's linked identities, oldest first."""
        return await self._store.list_user_identities(user_id)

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

    async def touch_user_identity(self, identity_id: str) -> None:
        """Record that an identity just signed in."""
        return await self._store.touch_user_identity(identity_id)

    async def unlink_user_identity(self, **fields: Any) -> str:
        """Remove one of an account's identities, optionally keeping its last way in."""
        return await self._store.unlink_user_identity(**fields)

    async def create_sso_user(self, **fields: Any) -> bool:
        """Create an account for a first single sign-on and link the identity to it."""
        return await self._store.create_sso_user(**fields)

    async def create_sso_flow(self, **fields: Any) -> None:
        """Record one redirect to an identity provider."""
        return await self._store.create_sso_flow(**fields)

    async def consume_sso_flow(self, state_hash: str, **fields: Any) -> Row | None:
        """Atomically claim an unused, unexpired flow for its provider and its browser."""
        return await self._store.consume_sso_flow(state_hash, **fields)

    async def mark_sso_reauth_verified(self, state_hash: str) -> None:
        """Record that a claimed re-authentication flow ended in a fresh sign-in."""
        return await self._store.mark_sso_reauth_verified(state_hash)

    async def consume_sso_reauth_proof(self, **fields: Any) -> bool:
        """Spend a recent re-authentication for one account, session and purpose."""
        return await self._store.consume_sso_reauth_proof(**fields)

    async def create_sso_pending_link(self, **fields: Any) -> None:
        """Hold an identity until the owner of the account it matched accepts it."""
        return await self._store.create_sso_pending_link(**fields)

    async def get_sso_pending_link(self, token_hash: str) -> Row | None:
        """Read a pending link that is still waiting, without claiming it."""
        return await self._store.get_sso_pending_link(token_hash)

    async def consume_sso_pending_link(self, token_hash: str) -> Row | None:
        """Atomically claim a pending link."""
        return await self._store.consume_sso_pending_link(token_hash)

    async def delete_sso_pending_link(self, token_hash: str) -> None:
        """Drop a pending link its browser declined."""
        return await self._store.delete_sso_pending_link(token_hash)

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

    async def get_organization(self, organization_id: str) -> Row | None:
        """One organization with its member count and the ids of its SSO connections."""
        return await self._store.get_organization(organization_id)

    async def list_organizations(self, **fields: Any) -> list[Row]:
        """Every organization, by name, with the usage of a span of UTC days when one is given."""
        return await self._store.list_organizations(**fields)

    async def list_organization_names(self) -> list[Row]:
        """Every organization's id and name, by name."""
        return await self._store.list_organization_names()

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

    async def get_provider_organization(self, provider_id: str) -> str | None:
        """The organization an ``SSO_PROVIDERS`` entry belongs to, if any."""
        return await self._store.get_provider_organization(provider_id)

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

    async def detach_organization_connection(
        self, organization_id: str, provider_id: str, **fields: Any
    ) -> bool:
        """Detach a provider from its organization; the members stay."""
        return await self._store.detach_organization_connection(
            organization_id, provider_id, **fields
        )

    async def get_organization_membership(self, user_id: str) -> Row | None:
        """The organization an account belongs to and its role there, if any."""
        return await self._store.get_organization_membership(user_id)

    async def list_organization_member_ids(self, organization_id: str) -> list[str]:
        """The account of every member of an organization, in no order."""
        return await self._store.list_organization_member_ids(organization_id)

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

    async def clear_organization_member_removal(self, user_id: str) -> None:
        """Forget that the organization removed an account."""
        return await self._store.clear_organization_member_removal(user_id)

    async def get_organization_spend_scope(self, user_id: str) -> Row | None:
        """The organization of an account as the request path checks it; None for none."""
        return await self._store.get_organization_spend_scope(user_id)

    async def list_organization_administrators(self, organization_id: str) -> list[Row]:
        """The members that have the administrator role, by email."""
        return await self._store.list_organization_administrators(organization_id)

    async def get_organization_month_spend(self, organization_id: str) -> Row:
        """What the organization's counter holds for this UTC month."""
        return await self._store.get_organization_month_spend(organization_id)

    async def list_organization_members(
        self, organization_id: str, **fields: Any
    ) -> tuple[int, list[Row]]:
        """One page of members with their usage in a span of UTC days."""
        return await self._store.list_organization_members(organization_id, **fields)

    async def get_organization_usage(self, organization_id: str, **fields: Any) -> Row:
        """The organization's totals, series and models in a span of UTC days."""
        return await self._store.get_organization_usage(organization_id, **fields)

    async def get_organization_request_volume(self, organization_id: str) -> Row:
        """The requests of the members in the last hour, day, week and month."""
        return await self._store.get_organization_request_volume(organization_id)

    async def list_organization_requests(self, organization_id: str, **fields: Any) -> list[Row]:
        """Requests of the organization's members, newest first, without their content."""
        return await self._store.list_organization_requests(organization_id, **fields)

    async def list_organization_audit(
        self, organization_id: str, **fields: Any
    ) -> tuple[int, list[Row]]:
        """One page of the audit rows that belong to an organization, newest first."""
        return await self._store.list_organization_audit(organization_id, **fields)

    # -- login events (pass-through) -----------------------------------------

    async def record_login_event(
        self,
        *,
        email: str,
        outcome: str,
        failure_reason: str | None,
        user_id: str | None,
        ip: str | None,
        user_agent: str | None,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.record_login_event(
            email=email,
            outcome=outcome,
            failure_reason=failure_reason,
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
        )

    async def purge_login_events_older_than(self, days: int) -> int:
        """Delegate to wrapped store."""
        return await self._store.purge_login_events_older_than(days)

    async def purge_login_events_for_user(self, user_id: str) -> int:
        """Delegate to wrapped store."""
        return await self._store.purge_login_events_for_user(user_id)

    # -- tokens (pass-through) -----------------------------------------------

    async def create_verification_token(
        self,
        *,
        token_hash: str,
        user_id: str,
        expires_at: datetime,
        pending_email: str | None = None,
    ) -> None:
        """Delegate to wrapped store."""
        if pending_email is not None:
            return await self._store.create_verification_token(
                token_hash=token_hash,
                user_id=user_id,
                expires_at=expires_at,
                pending_email=pending_email,
            )
        return await self._store.create_verification_token(
            token_hash=token_hash, user_id=user_id, expires_at=expires_at
        )

    async def get_verification_token(self, token_hash: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_verification_token(token_hash)

    async def mark_verification_used(self, token_hash: str) -> None:
        """Delegate to wrapped store."""
        return await self._store.mark_verification_used(token_hash)

    async def mark_user_email_verified(self, user_id: str) -> None:
        """Delegate then invalidate user + auth caches so verification is visible immediately."""
        await self._store.mark_user_email_verified(user_id)
        await self._cache.delete(self._user_key(user_id))
        # email_verified is carried in the cached auth contexts of this user's
        # keys, every one of which carries the user's tag.
        await self.invalidate_user_auth_caches(user_id)

    async def delete_user_verification_tokens(self, user_id: str) -> None:
        """Delegate to wrapped store."""
        return await self._store.delete_user_verification_tokens(user_id)

    async def create_reset_token(
        self, *, token_hash: str, user_id: str, expires_at: datetime
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.create_reset_token(
            token_hash=token_hash, user_id=user_id, expires_at=expires_at
        )

    async def get_reset_token(self, token_hash: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_reset_token(token_hash)

    async def mark_reset_used(self, token_hash: str) -> None:
        """Delegate to wrapped store."""
        return await self._store.mark_reset_used(token_hash)

    async def delete_user_reset_tokens(self, user_id: str) -> None:
        """Delegate to wrapped store."""
        return await self._store.delete_user_reset_tokens(user_id)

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

    async def redeem_reset_token(self, token_hash: str, *, password_hash: str) -> ResetRedemption:
        """Delegate, then forget the reset account's cached user row and session liveness."""
        redemption = await self._store.redeem_reset_token(token_hash, password_hash=password_hash)
        if redemption.user_id is not None:
            await self._cache.delete(self._user_key(redemption.user_id))
            await self._forget_sessions(redemption.user_id)
        return redemption

    # -- identity authorization codes (never cached) -------------------------
    #
    # Single-use codes must not be served from a cache: a cached read would
    # answer "unused" for a code the database has already burned.

    async def create_identity_auth_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        expires_at: datetime,
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.create_identity_auth_code(
            code_hash=code_hash,
            user_id=user_id,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            expires_at=expires_at,
        )

    async def consume_identity_auth_code(self, code_hash: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.consume_identity_auth_code(code_hash)

    # -- API key authorization codes (never cached) --------------------------
    #
    # Single-use for the same reason as identity codes: a cached "unused"
    # would let a code already exchanged create a second key.

    async def create_api_key_authorization_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        callback_url: str,
        code_challenge: str,
        expires_at: datetime,
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.create_api_key_authorization_code(
            code_hash=code_hash,
            user_id=user_id,
            callback_url=callback_url,
            code_challenge=code_challenge,
            expires_at=expires_at,
        )

    async def consume_api_key_authorization_code(self, code_hash: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.consume_api_key_authorization_code(code_hash)

    # -- application accounts (never cached) ---------------------------------

    async def application_account_user(self, *, application: str, handle_hash: str) -> str | None:
        """Delegate to wrapped store."""
        return await self._store.application_account_user(
            application=application, handle_hash=handle_hash
        )

    async def create_application_account(
        self,
        *,
        application: str,
        handle_hash: str,
        user_id: str,
        login_name: str,
        user_name: str,
        per_hour: int,
    ) -> tuple[str, bool]:
        """Delegate to wrapped store."""
        return await self._store.create_application_account(
            application=application,
            handle_hash=handle_hash,
            user_id=user_id,
            login_name=login_name,
            user_name=user_name,
            per_hour=per_hour,
        )

    async def revoke_older_application_keys(
        self, *, user_id: str, application: str, newer_than: int
    ) -> int:
        """Delegate then invalidate auth caches: a revoked key must stop at once."""
        revoked = await self._store.revoke_older_application_keys(
            user_id=user_id, application=application, newer_than=newer_than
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

    async def get_quota_context_for_user(self, user_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.get_quota_context_for_user(user_id)

    async def upsert_agent_grant(
        self,
        *,
        grant_id: str,
        user_id: str,
        external_job_id: str,
        external_attempt_id: str,
        allowed_models: list[str],
        expires_at: datetime,
    ) -> Row:
        """Delegate to wrapped store."""
        return await self._store.upsert_agent_grant(
            grant_id=grant_id,
            user_id=user_id,
            external_job_id=external_job_id,
            external_attempt_id=external_attempt_id,
            allowed_models=allowed_models,
            expires_at=expires_at,
        )

    async def get_agent_grant(self, grant_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_agent_grant(grant_id)

    async def renew_agent_grant(self, grant_id: str, *, expires_at: datetime) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.renew_agent_grant(grant_id, expires_at=expires_at)

    async def revoke_agent_grant(self, grant_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.revoke_agent_grant(grant_id)

    # -- audit (pass-through) ------------------------------------------------

    async def log_admin_action(
        self,
        *,
        action: str,
        details: dict[str, Any] | None = None,
        success: bool = True,
        actor: AuditActor | None = None,
        target: AuditTarget | None = None,
        organization_id: str | None = None,
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.log_admin_action(
            action=action,
            details=details,
            success=success,
            actor=actor,
            target=target,
            organization_id=organization_id,
        )

    async def list_audit_log(
        self,
        *,
        action: str | None = None,
        target_user_id: str | None = None,
        organization_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """Delegate to wrapped store."""
        return await self._store.list_audit_log(
            action=action,
            target_user_id=target_user_id,
            organization_id=organization_id,
            limit=limit,
            offset=offset,
        )

    async def list_audit_actions(self) -> list[str]:
        """Delegate to wrapped store."""
        return await self._store.list_audit_actions()

    # -- preferences (pass-through) ------------------------------------------

    async def get_user_preferences(self, user_id: str) -> dict[str, Any]:
        """Delegate to wrapped store."""
        return await self._store.get_user_preferences(user_id)

    async def _invalidate_preferences(self, user_id: str) -> None:
        # The auth contexts carry preferences (disabled models), so every
        # preference write drops this user's along with the user row -- and
        # only this user's: saving a layout must not flush everyone's auth.
        await self._cache.delete(self._user_key(user_id))
        await self.invalidate_user_auth_caches(user_id)

    async def set_user_preference(
        self, user_id: str, key: str, value: Any, *, max_total_bytes: int | None = None
    ) -> bool:
        """Delegate then invalidate user and auth caches."""
        found = await self._store.set_user_preference(
            user_id, key, value, max_total_bytes=max_total_bytes
        )
        await self._invalidate_preferences(user_id)
        return found

    async def delete_user_preference(self, user_id: str, key: str) -> bool:
        """Delegate then invalidate user and auth caches."""
        found = await self._store.delete_user_preference(user_id, key)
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

    async def get_user_avatar(self, user_id: str) -> str | None:
        """Delegate to wrapped store; portraits are not cached."""
        return await self._store.get_user_avatar(user_id)

    async def set_user_avatar(self, user_id: str, avatar_data_url: str | None) -> None:
        """Delegate to wrapped store."""
        await self._store.set_user_avatar(user_id, avatar_data_url)

    # -- signup domain allowlist (pass-through) ------------------------------

    async def list_signup_allowed_domains(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_signup_allowed_domains()

    async def add_signup_allowed_domain(
        self,
        *,
        domain: str,
        is_wildcard: bool,
        created_by: str | None,
    ) -> Row:
        """Delegate to wrapped store."""
        return await self._store.add_signup_allowed_domain(
            domain=domain, is_wildcard=is_wildcard, created_by=created_by
        )

    async def remove_signup_allowed_domain(self, *, domain: str, is_wildcard: bool) -> bool:
        """Delegate to wrapped store."""
        return await self._store.remove_signup_allowed_domain(
            domain=domain, is_wildcard=is_wildcard
        )

    async def signup_allowlist_is_empty(self) -> bool:
        """Delegate to wrapped store."""
        return await self._store.signup_allowlist_is_empty()

    async def is_signup_domain_allowed(self, email: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.is_signup_domain_allowed(email)

    # -- site settings (pass-through) -----------------------------------------

    async def get_setting(self, key: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_setting(key)

    async def set_setting(
        self, key: str, value: str, value_type: str, updated_by: str | None
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.set_setting(key, value, value_type, updated_by)

    async def set_settings(
        self, rows: Sequence[tuple[str, str, str]], updated_by: str | None
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.set_settings(rows, updated_by)

    async def delete_setting(self, key: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_setting(key)

    async def compare_and_set_setting(
        self,
        key: str,
        expected: str | None,
        value: str,
        value_type: str,
        updated_by: str | None,
    ) -> bool:
        """Delegate atomic publication without a process-local cache."""
        return await self._store.compare_and_set_setting(
            key, expected, value, value_type, updated_by
        )

    async def insert_setting_within_limits(
        self,
        key: str,
        value: str,
        value_type: str,
        updated_by: str | None,
        limits: Sequence[tuple[str, int]],
    ) -> bool:
        """Delegate the atomic insert without a process-local cache."""
        return await self._store.insert_setting_within_limits(
            key, value, value_type, updated_by, limits
        )

    async def list_settings(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_settings()

    async def get_model_visibility_override(self, model_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_model_visibility_override(model_id)

    async def set_model_visibility_override(
        self,
        model_id: str,
        required_role: str,
        updated_by: str | None,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.set_model_visibility_override(model_id, required_role, updated_by)

    async def delete_model_visibility_override(self, model_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_model_visibility_override(model_id)

    async def list_model_visibility_overrides(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_model_visibility_overrides()

    async def list_disabled_providers(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_disabled_providers()

    async def set_provider_disabled(self, provider: str, updated_by: str | None) -> None:
        """Delegate to wrapped store."""
        await self._store.set_provider_disabled(provider, updated_by)

    async def clear_provider_disabled(self, provider: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.clear_provider_disabled(provider)

    async def get_model_concurrency_exemption(self, model_id: str) -> Row | None:
        """Delegate to wrapped store."""
        return await self._store.get_model_concurrency_exemption(model_id)

    async def set_model_concurrency_exemption(
        self,
        model_id: str,
        updated_by: str | None,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.set_model_concurrency_exemption(model_id, updated_by)

    async def delete_model_concurrency_exemption(self, model_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_model_concurrency_exemption(model_id)

    async def list_model_concurrency_exemptions(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_model_concurrency_exemptions()

    async def list_weight_overrides_for_model(self, model_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_weight_overrides_for_model(model_id)

    async def list_all_weight_overrides(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_all_weight_overrides()

    async def upsert_weight_override(
        self,
        model_id: str,
        endpoint_id: str,
        weight: float,
        updated_by: str | None,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.upsert_weight_override(model_id, endpoint_id, weight, updated_by)

    async def delete_weight_override(self, model_id: str, endpoint_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_weight_override(model_id, endpoint_id)

    async def list_route_capability_overrides_for_model(self, model_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_route_capability_overrides_for_model(model_id)

    async def list_all_route_capability_overrides(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_all_route_capability_overrides()

    async def upsert_route_capability_override(
        self,
        model_id: str,
        route_id: str,
        capabilities: dict[str, Any],
        updated_by: str | None,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.upsert_route_capability_override(
            model_id, route_id, capabilities, updated_by
        )

    async def delete_route_capability_override(self, model_id: str, route_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_route_capability_override(model_id, route_id)

    async def list_provider_route_configs_for_model(self, model_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_route_configs_for_model(model_id)

    async def list_all_provider_route_configs(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_all_provider_route_configs()

    async def upsert_provider_route_config(
        self,
        model_id: str,
        route_id: str,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        updated_by: str | None,
        deployment_type: str | None = None,
        deployment_type_inferred: bool = False,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.upsert_provider_route_config(
            model_id,
            route_id,
            provider,
            openrouter_sort,
            base_url,
            api_key_id,
            provider_model_id,
            quota_limit,
            concurrency_limit,
            updated_by,
            deployment_type=deployment_type,
            deployment_type_inferred=deployment_type_inferred,
        )

    async def delete_provider_route_config(self, model_id: str, route_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_provider_route_config(model_id, route_id)

    async def list_provider_route_candidates_for_model(self, model_id: str) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_route_candidates_for_model(model_id)

    async def list_all_provider_route_candidates(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_all_provider_route_candidates()

    async def upsert_provider_route_candidate(
        self,
        model_id: str,
        route_id: str,
        route_type: str,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        weight: float,
        pricing: dict[str, str] | None,
        capabilities: dict[str, Any] | None,
        updated_by: str | None,
        deployment_type: str | None = None,
        endpoint_id: str | None = None,
        deployment_type_inferred: bool = False,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.upsert_provider_route_candidate(
            model_id,
            route_id,
            route_type,
            provider,
            openrouter_sort,
            base_url,
            api_key_id,
            provider_model_id,
            quota_limit,
            concurrency_limit,
            weight,
            pricing,
            capabilities,
            updated_by,
            deployment_type=deployment_type,
            endpoint_id=endpoint_id,
            deployment_type_inferred=deployment_type_inferred,
        )

    async def update_provider_route_candidate(
        self,
        model_id: str,
        route_id: str,
        *,
        expected_updated_at: datetime,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        pricing: dict[str, str] | None,
        deployment_type: str,
        endpoint_id: str | None,
        previous_endpoint_id: str,
        updated_by: str | None,
        deployment_type_inferred: bool = False,
    ) -> datetime | None:
        """Delegate to wrapped store."""
        return await self._store.update_provider_route_candidate(
            model_id,
            route_id,
            expected_updated_at=expected_updated_at,
            provider=provider,
            openrouter_sort=openrouter_sort,
            base_url=base_url,
            api_key_id=api_key_id,
            provider_model_id=provider_model_id,
            quota_limit=quota_limit,
            concurrency_limit=concurrency_limit,
            pricing=pricing,
            deployment_type=deployment_type,
            endpoint_id=endpoint_id,
            previous_endpoint_id=previous_endpoint_id,
            updated_by=updated_by,
            deployment_type_inferred=deployment_type_inferred,
        )

    async def list_all_provider_route_states(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_all_provider_route_states()

    async def list_all_provider_route_batch_policies(self) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_all_provider_route_batch_policies()

    async def set_provider_route_batch_policy(
        self,
        model_id: str,
        route_id: str,
        *,
        batch_allowed: bool | None,
        updated_by: str | None,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.set_provider_route_batch_policy(
            model_id, route_id, batch_allowed=batch_allowed, updated_by=updated_by
        )

    async def set_provider_route_state(
        self,
        model_id: str,
        route_id: str,
        *,
        disabled: bool,
        removed: bool,
        updated_by: str | None,
        expected_disabled: bool | None = None,
        expected_removed: bool | None = None,
    ) -> bool:
        """Delegate to wrapped store."""
        return await self._store.set_provider_route_state(
            model_id,
            route_id,
            disabled=disabled,
            removed=removed,
            updated_by=updated_by,
            expected_disabled=expected_disabled,
            expected_removed=expected_removed,
        )

    async def delete_provider_route_candidate(self, model_id: str, route_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_provider_route_candidate(model_id, route_id)

    async def delete_provider_route_candidate_with_config(
        self,
        model_id: str,
        route_id: str,
    ) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_provider_route_candidate_with_config(model_id, route_id)

    async def delete_runtime_model_state(
        self,
        model_id: str,
        setting_keys: Sequence[str],
    ) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_runtime_model_state(model_id, setting_keys)

    async def insert_routewise_probe_sample(
        self,
        *,
        model_id: str,
        endpoint_id: str,
        ttft_ms: float | None,
        ok: bool,
        error: str | None,
        cost_usd: float | None,
        checked_at: datetime | None = None,
    ) -> int | None:
        """Delegate to wrapped store."""
        return await self._store.insert_routewise_probe_sample(
            model_id=model_id,
            endpoint_id=endpoint_id,
            ttft_ms=ttft_ms,
            ok=ok,
            error=error,
            cost_usd=cost_usd,
            checked_at=checked_at,
        )

    async def list_routewise_probe_samples(
        self,
        *,
        model_id: str | None = None,
        endpoint_id: str | None = None,
        since: datetime | None = None,
        after_id: int | None = None,
        newest_first: bool = False,
        limit: int = 1000,
    ) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.list_routewise_probe_samples(
            model_id=model_id,
            endpoint_id=endpoint_id,
            since=since,
            after_id=after_id,
            newest_first=newest_first,
            limit=limit,
        )

    async def try_acquire_routewise_probe_lease(
        self,
        *,
        lease_key: str,
        holder_id: str,
        ttl_sec: float,
    ) -> bool:
        """Delegate to wrapped store."""
        return await self._store.try_acquire_routewise_probe_lease(
            lease_key=lease_key,
            holder_id=holder_id,
            ttl_sec=ttl_sec,
        )

    # -- cost counters (pass-through) ----------------------------------------

    async def increment_user_cost_amount(
        self,
        user_id: str,
        cost: Decimal | float,
        *,
        day: str | None = None,
        api_key_id: int | None = None,
        requests: int = 1,
        project_id: str | None = None,
    ) -> None:
        """Delegate the atomic native counter increment to the wrapped store."""
        return await self._store.increment_user_cost_amount(
            user_id,
            cost,
            day=day,
            api_key_id=api_key_id,
            requests=requests,
            project_id=project_id,
        )

    async def get_user_cost_today_amount(self, user_id: str) -> Decimal:
        """Read today's native ledger amount from the wrapped store."""
        return await self._store.get_user_cost_today_amount(user_id)

    async def get_user_cost_month_amount(self, user_id: str) -> Decimal:
        """Read this month's native ledger amount from the wrapped store."""
        return await self._store.get_user_cost_month_amount(user_id)

    async def increment_user_cost(
        self,
        user_id: str,
        cost_usd: float,
        *,
        day: str | None = None,
        api_key_id: int | None = None,
        requests: int = 1,
        project_id: str | None = None,
    ) -> None:
        """Delegate to wrapped store."""
        return await self._store.increment_user_cost(
            user_id,
            cost_usd,
            day=day,
            api_key_id=api_key_id,
            requests=requests,
            project_id=project_id,
        )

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

    async def increment_user_costs(self, increments: Sequence[CostIncrement]) -> None:
        """Delegate to wrapped store."""
        await self._store.increment_user_costs(increments)

    async def get_user_cost_today(self, user_id: str) -> float:
        """Delegate to wrapped store."""
        return await self._store.get_user_cost_today(user_id)

    async def get_user_cost_period(self, user_id: str, period: Literal["today", "month"]) -> float:
        """Delegate to wrapped store."""
        return await self._store.get_user_cost_period(user_id, period)

    async def query_users_at_daily_quota(
        self,
        *,
        limit: int = 500,
    ) -> list[tuple[str, str, float, float]]:
        """Delegate to wrapped store.

        Deliberately uncached, like the threshold query it replaces: the alert
        job's whole job is to notice the moment a user crosses their cap, and a
        cached answer would date the alert by the TTL.
        """
        return await self._store.query_users_at_daily_quota(limit=limit)

    async def get_batch_usage_amount(
        self, user_ids: list[str], period: Literal["today", "month"]
    ) -> dict[str, Decimal]:
        """Read native batch totals from the wrapped store."""
        return await self._store.get_batch_usage_amount(user_ids, period)

    async def get_batch_usage(
        self, user_ids: list[str], period: Literal["today", "month"]
    ) -> dict[str, float]:
        """Delegate to wrapped store."""
        return await self._store.get_batch_usage(user_ids, period)

    async def get_user_cost_history(self, user_id: str, days: int = 7) -> list[Row]:
        """Delegate to wrapped store."""
        return await self._store.get_user_cost_history(user_id, days=days)

    async def get_bulk_user_cost_history(
        self, user_ids: list[str], days: int = 7
    ) -> dict[str, list[Row]]:
        """Delegate to wrapped store."""
        return await self._store.get_bulk_user_cost_history(user_ids, days=days)

    async def get_users_summary(self, **kwargs: Any) -> Row:
        """Delegate to wrapped store (no caching — admin dashboard endpoint)."""
        return await self._store.get_users_summary(**kwargs)

    # -- provider api keys (pass-through) ------------------------------------

    async def add_provider_key(
        self,
        *,
        provider: str,
        api_key: str,
        label: str | None,
        created_by: str | None,
        key_id: str | None = None,
        min_role: str = "free",
    ) -> str:
        """Delegate to wrapped store."""
        return await self._store.add_provider_key(
            provider=provider,
            api_key=api_key,
            label=label,
            created_by=created_by,
            key_id=key_id,
            min_role=min_role,
        )

    async def list_provider_definitions(self) -> list[ProviderDefinitionRow]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_definitions()

    async def get_provider_definition(self, provider: str) -> ProviderDefinitionRow | None:
        """Delegate to wrapped store."""
        return await self._store.get_provider_definition(provider)

    async def upsert_provider_definition(
        self,
        *,
        provider: str,
        display_name: str,
        adapter_kind: str,
        default_base_url: str,
        created_by: str | None,
        status: str = "active",
        serves_without_key: bool | None = None,
    ) -> ProviderDefinitionRow:
        """Delegate to wrapped store."""
        return await self._store.upsert_provider_definition(
            provider=provider,
            display_name=display_name,
            adapter_kind=adapter_kind,
            default_base_url=default_base_url,
            created_by=created_by,
            status=status,
            serves_without_key=serves_without_key,
        )

    async def delete_provider_definition(self, provider: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_provider_definition(provider)

    async def delete_provider_keys_for_provider(self, provider: str) -> int:
        """Delegate to wrapped store."""
        return await self._store.delete_provider_keys_for_provider(provider)

    async def list_provider_keys(self, provider: str | None = None) -> list[ProviderKeyRow]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_keys(provider)

    async def list_provider_keys_full(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> list[str]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_keys_full(provider, exclude_ids=exclude_ids)

    async def list_provider_key_values(self, provider: str) -> dict[str, str]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_key_values(provider)

    async def list_provider_key_min_roles(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> dict[str, str]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_key_min_roles(provider, exclude_ids=exclude_ids)

    async def get_provider_key_full(self, key_id: str) -> tuple[str, str] | None:
        """Delegate to wrapped store."""
        return await self._store.get_provider_key_full(key_id)

    async def get_provider_key_min_role(self, key_id: str) -> str | None:
        """Delegate to wrapped store."""
        return await self._store.get_provider_key_min_role(key_id)

    async def set_provider_key_min_role(self, key_id: str, min_role: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.set_provider_key_min_role(key_id, min_role)

    async def set_provider_key_status(self, key_id: str, status: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.set_provider_key_status(key_id, status)

    async def delete_provider_key(self, key_id: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.delete_provider_key(key_id)

    async def disable_provider_env_key(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        disabled_by: str | None,
        removed: bool = False,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.disable_provider_env_key(
            provider=provider,
            key_hash=key_hash,
            key_prefix=key_prefix,
            disabled_by=disabled_by,
            removed=removed,
        )

    async def list_disabled_provider_env_key_hashes(self, provider: str) -> set[str]:
        """Delegate to wrapped store."""
        return await self._store.list_disabled_provider_env_key_hashes(provider)

    async def list_removed_provider_env_key_hashes(self, provider: str) -> set[str]:
        """Delegate to wrapped store."""
        return await self._store.list_removed_provider_env_key_hashes(provider)

    async def list_disabled_provider_env_keys(self, provider: str) -> list[tuple[str, str]]:
        """Delegate to wrapped store."""
        return await self._store.list_disabled_provider_env_keys(provider)

    async def enable_provider_env_key(self, provider: str, key_hash: str) -> bool:
        """Delegate to wrapped store."""
        return await self._store.enable_provider_env_key(provider, key_hash)

    async def set_provider_env_key_min_role(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        min_role: str,
        updated_by: str | None,
    ) -> None:
        """Delegate to wrapped store."""
        await self._store.set_provider_env_key_min_role(
            provider=provider,
            key_hash=key_hash,
            key_prefix=key_prefix,
            min_role=min_role,
            updated_by=updated_by,
        )

    async def list_provider_env_key_min_roles(self, provider: str) -> dict[str, str]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_env_key_min_roles(provider)

    async def list_provider_env_key_reservations(
        self,
        provider: str,
    ) -> list[tuple[str, str, str]]:
        """Delegate to wrapped store."""
        return await self._store.list_provider_env_key_reservations(provider)

    async def list_all_disabled_provider_env_keys(self) -> list[tuple[str, str, str]]:
        """Delegate to wrapped store."""
        return await self._store.list_all_disabled_provider_env_keys()

    async def list_all_provider_env_key_reservations(self) -> list[tuple[str, str, str, str]]:
        """Delegate to wrapped store."""
        return await self._store.list_all_provider_env_key_reservations()


__all__ = ["CachedOperationalStore"]
