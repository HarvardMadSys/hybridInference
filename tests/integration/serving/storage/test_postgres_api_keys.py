"""The admin API-key methods of ``PostgresOperationalStore`` against real SQL.

The admin routes are tested with these methods mocked, so until now none of
their SQL had run against PostgreSQL. What matters most is the history a user
accumulates: revoking a key and creating a new one leaves the revoked row
behind, and every method here must pick the live key out of that history and
never bring a revoked credential back.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from serving.exceptions import (
    AccountKeysExpiredError,
    AccountKeysSuspendedError,
    KeyOwnerSuspendedError,
)
from serving.storage.cache import CachedOperationalStore
from serving.storage.cache_backend import InMemoryCache
from serving.storage.postgres_operational import PostgresOperationalStore, _lock_account_keys
from tests.fixtures import postgres

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

_PREFIX = "sk-admkey"


@pytest_asyncio.fixture
async def keys():
    """A store and its pool, with this file's users and keys wiped around each test."""
    pool = await postgres.create_pool(min_size=1, max_size=5)
    store = PostgresOperationalStore(pool)
    await store.initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute(f"DELETE FROM api_keys WHERE key_prefix LIKE '{_PREFIX}%'")
            await conn.execute("DELETE FROM api_key_daily_cost WHERE user_id LIKE 'u-admkey-%'")
            await conn.execute("DELETE FROM user_daily_cost WHERE user_id LIKE 'u-admkey-%'")
            await conn.execute("DELETE FROM users WHERE id LIKE 'u-admkey-%'")

    await _wipe()
    try:
        yield store, pool
    finally:
        await _wipe()
        await pool.close()


async def _user(store: PostgresOperationalStore, user_id: str) -> None:
    await store.create_user(user_id=user_id, email=f"{user_id}@example.com", password_hash="x")


async def _key(pool: Any, user_id: str, name: str, status: str, metadata: str | None = None):
    """Insert a key row directly, so a test controls its status and history."""
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, status, metadata) "
            "VALUES ($1, $2, $3, $3, $4, $5::jsonb)",
            f"hash-{name}",
            f"{_PREFIX}-{name}",
            user_id,
            status,
            metadata,
        )


async def _rows(pool: Any, user_id: str) -> dict[str, dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key_prefix, key_hash, status, notes, metadata FROM api_keys WHERE user_id = $1",
            user_id,
        )
    return {row["key_prefix"]: dict(row) for row in rows}


# --- get_key_detail: the live key out of a user's history -------------------


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        (["active", "revoked"], "active"),  # the newer revoked row does not win
        (["suspended", "revoked"], "suspended"),
        (["revoked", "revoked"], "revoked"),
    ],
)
async def test_detail_prefers_the_live_key_over_newer_history(keys, history, expected):
    store, pool = keys
    await _user(store, "u-admkey-hist")
    for index, status in enumerate(history):
        await _key(pool, "u-admkey-hist", f"hist{index}-{status}", status)

    detail = await store.get_key_detail("u-admkey-hist")

    assert detail is not None and detail["status"] == expected
    if history.count(expected) == 2:
        # Within one status, the newest row.
        assert detail["key_prefix"] == f"{_PREFIX}-hist1-{expected}"


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ('{"team": "ml", "tier": 2}', {"team": "ml", "tier": 2}),
        ('["not", "an", "object"]', None),  # the response model expects a mapping
        (None, None),
    ],
)
async def test_detail_decodes_metadata_to_a_mapping(keys, stored, expected):
    store, pool = keys
    await _user(store, "u-admkey-meta")
    await _key(pool, "u-admkey-meta", "meta", "active", stored)

    detail = await store.get_key_detail("u-admkey-meta")

    assert detail is not None and detail["metadata"] == expected


# --- list_keys: filter, count and page with the same placeholders ----------


async def test_list_counts_and_pages_within_a_status(keys):
    """The status filter shifts every placeholder; count and page must agree."""
    store, pool = keys
    before, _ = await store.list_keys(status="suspended", limit=1)
    for index in range(3):
        await _user(store, f"u-admkey-list{index}")
        await _key(pool, f"u-admkey-list{index}", f"list{index}", "suspended")
    await _user(store, "u-admkey-listactive")
    await _key(pool, "u-admkey-listactive", "listactive", "active")

    total, first = await store.list_keys(status="suspended", limit=1, offset=0)
    _, second = await store.list_keys(status="suspended", limit=1, offset=1)

    assert total == before + 3
    # Newest first; this test's rows are the newest in the table.
    assert [row["key_prefix"] for row in first + second] == [
        f"{_PREFIX}-list2",
        f"{_PREFIX}-list1",
    ]
    assert {row["status"] for row in first + second} == {"suspended"}


async def test_list_without_a_filter_counts_every_status(keys):
    store, pool = keys
    before, _ = await store.list_keys(limit=1)
    await _user(store, "u-admkey-all")
    await _key(pool, "u-admkey-all", "all-revoked", "revoked")
    await _key(pool, "u-admkey-all", "all-active", "active")

    total, rows = await store.list_keys(limit=2)

    assert total == before + 2
    assert [row["key_prefix"] for row in rows] == [
        f"{_PREFIX}-all-active",
        f"{_PREFIX}-all-revoked",
    ]
    # The list never carries the credential itself.
    assert all("key_hash" not in row for row in rows)


# --- update_key / revoke_key: never resurrect a revoked key ------------------


async def test_update_leaves_revoked_rows_alone(keys):
    store, pool = keys
    await _user(store, "u-admkey-upd")
    await _key(pool, "u-admkey-upd", "upd-old", "revoked")
    await _key(pool, "u-admkey-upd", "upd-live", "active")

    await store.update_key("u-admkey-upd", notes="rotated", metadata={"owner": "ops"})

    rows = await _rows(pool, "u-admkey-upd")
    assert rows[f"{_PREFIX}-upd-live"]["notes"] == "rotated"
    assert json.loads(rows[f"{_PREFIX}-upd-live"]["metadata"]) == {"owner": "ops"}
    assert rows[f"{_PREFIX}-upd-old"]["notes"] is None
    assert rows[f"{_PREFIX}-upd-old"]["status"] == "revoked"


async def test_update_refuses_a_column_outside_the_allow_list(keys):
    store, pool = keys
    await _user(store, "u-admkey-col")
    await _key(pool, "u-admkey-col", "col", "active")

    with pytest.raises(ValueError, match="key_hash"):
        await store.update_key("u-admkey-col", key_hash="attacker-chosen")

    assert (await _rows(pool, "u-admkey-col"))[f"{_PREFIX}-col"]["key_hash"] == "hash-col"


async def test_revoke_soft_keeps_the_rows_and_hard_deletes_them(keys):
    store, pool = keys
    for user in ("u-admkey-soft", "u-admkey-hard"):
        await _user(store, user)
        await _key(pool, user, f"{user[9:]}-a", "active")
        await _key(pool, user, f"{user[9:]}-b", "suspended")

    await store.revoke_key("u-admkey-soft")
    await store.revoke_key("u-admkey-hard", hard_delete=True)

    assert {row["status"] for row in (await _rows(pool, "u-admkey-soft")).values()} == {"revoked"}
    assert await _rows(pool, "u-admkey-hard") == {}
    assert await store.get_key_detail("u-admkey-hard") is None


@pytest.mark.parametrize(
    "revoke",
    [
        pytest.param(lambda s, uid: s.revoke_key(uid), id="revoke"),
        pytest.param(lambda s, uid: s.suspend_user(uid), id="suspend"),
        pytest.param(lambda s, uid: s.delete_user(uid), id="delete"),
        pytest.param(lambda s, uid: s.update_key(uid, status="revoked"), id="update"),
        pytest.param(
            lambda s, uid: s.delete_account_key(
                uid, f"{_PREFIX}-when-live", new_key_daily_quota_usd=Decimal("5")
            ),
            id="owner",
        ),
    ],
)
async def test_a_revocation_records_when_and_leaves_earlier_ones_as_they_were(keys, revoke):
    store, pool = keys
    uid = "u-admkey-when"
    earlier = datetime(2026, 1, 1, tzinfo=UTC)
    await _user(store, uid)
    for name, status in (("live", "active"), ("old", "revoked"), ("unknown", "revoked")):
        await _key(pool, uid, f"when-{name}", status)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET revoked_at = $2 WHERE key_prefix = $1",
            f"{_PREFIX}-when-old",
            earlier,
        )
        before = await conn.fetchval("SELECT NOW()")

    await revoke(store, uid)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key_prefix, status, revoked_at FROM api_keys WHERE user_id = $1", uid
        )
    revoked_at = {
        row["key_prefix"].removeprefix(f"{_PREFIX}-when-"): row["revoked_at"] for row in rows
    }
    assert {row["status"] for row in rows} == {"revoked"}
    assert revoked_at["live"] is not None
    assert revoked_at["live"] >= before
    assert (revoked_at["old"], revoked_at["unknown"]) == (earlier, None)


# --- the account quota: one value on every unrevoked key of an account ------


async def _set_quota(pool: Any, name: str, daily: str | None, monthly: str | None = None) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET quota_daily_cost_usd = $2::numeric, "
            "quota_monthly_cost_usd = $3::numeric WHERE key_prefix = $1",
            f"{_PREFIX}-{name}",
            daily,
            monthly,
        )


async def _quotas(pool: Any, user_id: str) -> dict[str, tuple[Any, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key_prefix, quota_daily_cost_usd, quota_monthly_cost_usd "
            "FROM api_keys WHERE user_id = $1",
            user_id,
        )
    return {
        row["key_prefix"].removeprefix(f"{_PREFIX}-"): (
            None if row["quota_daily_cost_usd"] is None else str(row["quota_daily_cost_usd"]),
            None if row["quota_monthly_cost_usd"] is None else str(row["quota_monthly_cost_usd"]),
        )
        for row in rows
    }


async def _create(store: PostgresOperationalStore, user_id: str, tag: str, **kwargs: Any) -> None:
    """Create key ``{_PREFIX}-{tag}`` through the store; *kwargs* go to ``create_key``."""
    await store.create_key(
        key_hash=f"hash-{tag}", key_prefix=f"{_PREFIX}-{tag}", user_id=user_id, **kwargs
    )


async def test_a_users_new_key_inherits_the_account_quota(keys):
    """A key a user adds takes the account's quota, not the role default it was offered."""
    store, pool = keys
    await _user(store, "u-admkey-inh")
    await _key(pool, "u-admkey-inh", "inh-old", "active")
    await _set_quota(pool, "inh-old", "42.0000", "500.0000")

    await _create(
        store, "u-admkey-inh", "inh-new", quota_daily_cost_usd=100.0, inherit_account_quota=True
    )

    assert (await _quotas(pool, "u-admkey-inh"))["inh-new"] == ("42.0000", "500.0000")


async def test_an_inherited_null_quota_stays_null(keys):
    """NULL is the default limit, and a sibling must read the same default -- not the offer."""
    store, pool = keys
    await _user(store, "u-admkey-inhnull")
    await _key(pool, "u-admkey-inhnull", "inhnull-old", "active")
    await _set_quota(pool, "inhnull-old", None)

    await _create(
        store,
        "u-admkey-inhnull",
        "inhnull-new",
        quota_daily_cost_usd=100.0,
        inherit_account_quota=True,
    )

    assert (await _quotas(pool, "u-admkey-inhnull"))["inhnull-new"] == (None, None)


async def test_a_first_key_takes_the_offered_quota(keys):
    """An account that never held a key has no quota of its own yet."""
    store, pool = keys
    await _user(store, "u-admkey-first")

    await _create(
        store, "u-admkey-first", "first-new", quota_daily_cost_usd=100.0, inherit_account_quota=True
    )

    assert (await _quotas(pool, "u-admkey-first"))["first-new"] == ("100.0000", None)


async def test_a_key_made_without_an_account_id_belongs_to_its_user(keys):
    """Administrators' key creation names no ``account_id``, which the console lists keys by."""
    store, _pool = keys
    await _user(store, "u-admkey-acct")

    await _create(store, "u-admkey-acct", "acct-new")

    listed = await store.list_account_keys("u-admkey-acct")
    assert [row["key_prefix"] for row in listed] == [f"{_PREFIX}-acct-new"]


async def test_revoking_every_key_does_not_reset_the_account_quota(keys):
    """An admin's cut and monthly cap outlive the keys they were set on (H19).

    Revoking every key and creating one used to give the new key the role
    default and no monthly cap.
    """
    store, pool = keys
    await _user(store, "u-admkey-cut")
    await _key(pool, "u-admkey-cut", "cut-old", "revoked")
    await _set_quota(pool, "cut-old", "2.0000", "20.0000")

    await _create(
        store, "u-admkey-cut", "cut-new", quota_daily_cost_usd=100.0, inherit_account_quota=True
    )

    assert (await _quotas(pool, "u-admkey-cut"))["cut-new"] == ("2.0000", "20.0000")


async def test_with_no_live_key_the_most_recently_used_revoked_key_holds_the_quota(keys):
    """The key revoked last carried the account's quota when it went.

    Here an older key was used after a newer one was revoked, as it is when a
    spare key is revoked unused: the older key, revoked later, holds the quota.
    """
    store, pool = keys
    user = "u-admkey-last"
    await _user(store, user)
    await _key(pool, user, "last-old", "revoked")
    await _key(pool, user, "last-spare", "revoked")
    await _set_quota(pool, "last-old", "2.0000", "20.0000")
    await _set_quota(pool, "last-spare", "100.0000")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET created_at = NOW() - INTERVAL '2 days', "
            "last_used_at = NOW() - INTERVAL '1 hour' WHERE key_prefix = $1",
            f"{_PREFIX}-last-old",
        )
        await conn.execute(
            "UPDATE api_keys SET created_at = NOW() - INTERVAL '1 day', last_used_at = NULL "
            "WHERE key_prefix = $1",
            f"{_PREFIX}-last-spare",
        )

    await _create(store, user, "last-new", quota_daily_cost_usd=100.0, inherit_account_quota=True)

    assert (await _quotas(pool, user))["last-new"] == ("2.0000", "20.0000")


async def test_a_live_key_holds_the_quota_over_any_revoked_one(keys):
    store, pool = keys
    user = "u-admkey-live"
    await _user(store, user)
    await _key(pool, user, "live-dead", "revoked")
    await _key(pool, user, "live-on", "active")
    await _set_quota(pool, "live-dead", "2.0000", "20.0000")
    await _set_quota(pool, "live-on", "300.0000")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET last_used_at = NOW() + INTERVAL '1 hour' WHERE key_prefix = $1",
            f"{_PREFIX}-live-dead",
        )

    await _create(store, user, "live-new", quota_daily_cost_usd=100.0, inherit_account_quota=True)

    assert (await _quotas(pool, user))["live-new"] == ("300.0000", None)


async def test_an_admin_key_sets_the_account_quota_on_every_live_key(keys):
    """Without inheriting, the given quota becomes the account's; revoked rows keep theirs."""
    store, pool = keys
    await _user(store, "u-admkey-set")
    await _key(pool, "u-admkey-set", "set-live", "active")
    await _key(pool, "u-admkey-set", "set-dead", "revoked")
    await _set_quota(pool, "set-live", "5.0000")
    await _set_quota(pool, "set-dead", "6.0000")

    await _create(
        store,
        "u-admkey-set",
        "set-new",
        quota_daily_cost_usd=250.0,
        quota_monthly_cost_usd=900.0,
    )

    assert await _quotas(pool, "u-admkey-set") == {
        "set-new": ("250.0000", "900.0000"),
        "set-live": ("250.0000", "900.0000"),
        "set-dead": ("6.0000", None),
    }


async def test_update_writes_the_quota_to_every_live_key(keys):
    store, pool = keys
    await _user(store, "u-admkey-updq")
    await _key(pool, "u-admkey-updq", "updq-live", "active")
    await _key(pool, "u-admkey-updq", "updq-susp", "suspended")
    await _key(pool, "u-admkey-updq", "updq-dead", "revoked")

    await store.update_key("u-admkey-updq", quota_daily_cost_usd=33)

    quotas = await _quotas(pool, "u-admkey-updq")
    assert quotas["updq-live"][0] == quotas["updq-susp"][0] == "33.0000"
    assert quotas["updq-dead"][0] == "1000.0000"


async def test_role_quota_reaches_suspended_keys_and_counts_what_it_writes(keys):
    """A suspended key that missed the bulk write would come back with a stale limit."""
    store, pool = keys
    async with pool.acquire() as conn:
        before_keys, before_users = await store.count_active_keys_for_role("pro")
        await _user(store, "u-admkey-role")
        await conn.execute("UPDATE users SET role = 'pro' WHERE id = 'u-admkey-role'")
    await _key(pool, "u-admkey-role", "role-live", "active")
    await _key(pool, "u-admkey-role", "role-susp", "suspended")
    await _key(pool, "u-admkey-role", "role-dead", "revoked")

    assert await store.count_active_keys_for_role("pro") == (before_keys + 2, before_users + 1)
    updated = await store.apply_role_quota("pro", quota=Decimal("77.00"))

    quotas = await _quotas(pool, "u-admkey-role")
    assert updated >= 2
    assert quotas["role-live"][0] == quotas["role-susp"][0] == "77.0000"
    assert quotas["role-dead"][0] == "1000.0000"


async def test_the_grant_quota_lookup_answers_with_one_row_per_account(keys):
    store, pool = keys
    await _user(store, "u-admkey-grant")
    await _key(pool, "u-admkey-grant", "grant-live", "active")
    await _set_quota(pool, "grant-live", "12.0000")

    rows = await store.get_quota_context_for_user("u-admkey-grant")

    assert [str(row["quota_daily_cost_usd"]) for row in rows] == ["12.0000"]


def _recorded(row: dict[str, Any] | None) -> tuple[Any, ...] | None:
    """An account's recorded quota as ``get_account_quota`` answers it."""
    if row is None:
        return None
    return tuple(
        row[column]
        for column in (
            "quota_daily_cost_usd",
            "quota_monthly_cost_usd",
            "quota_daily_cost_amount",
            "quota_monthly_cost_amount",
            "has_key",
        )
    )


async def test_the_recorded_account_quota_outlives_the_keys(keys):
    """What an account without a live key is held to: the quota its next key takes."""
    store, _pool = keys
    user = "u-admkey-rec"
    await _user(store, user)
    never_held_a_key = await store.get_account_quota(user)
    await _create(store, user, "rec-first", quota_daily_cost_usd=100.0, inherit_account_quota=True)
    await store.update_key(user, quota_daily_cost_usd=2, quota_monthly_cost_usd=20)

    await store.revoke_key(user)
    revoked = await store.get_account_quota(user)
    await store.revoke_key(user, hard_delete=True)
    deleted = await store.get_account_quota(user)

    assert never_held_a_key is None
    # In USD and in the ledger's amounts (USD here).
    assert _recorded(revoked) == (2, 20, 2, 20, True)
    # With every key row gone, the account's record still holds it.
    assert _recorded(deleted) == (2, 20, 2, 20, False)


async def test_without_a_record_the_last_revoked_keys_copy_is_the_account_quota(keys):
    store, pool = keys
    user = "u-admkey-copy"
    await _user(store, user)
    await _key(pool, user, "copy-old", "revoked")
    await _set_quota(pool, "copy-old", "3.0000", "30.0000")

    recorded = _recorded(await store.get_account_quota(user))

    assert recorded is not None
    assert (recorded[0], recorded[1], recorded[4]) == (3, 30, True)


# --- several keys per account ------------------------------------------------


async def test_the_cap_counts_only_active_keys(keys):
    from serving.exceptions import APIKeyLimitReachedError

    store, pool = keys
    await _user(store, "u-admkey-cap")
    await _key(pool, "u-admkey-cap", "cap-a", "active")
    await _key(pool, "u-admkey-cap", "cap-dead", "revoked")

    await _create(store, "u-admkey-cap", "cap-b", max_active_keys=2)
    with pytest.raises(APIKeyLimitReachedError) as refused:
        await _create(store, "u-admkey-cap", "cap-c", max_active_keys=2)

    assert refused.value.limit == 2
    assert await store.count_active_keys("u-admkey-cap") == 2


async def test_listing_puts_live_keys_first_and_carries_names(keys):
    store, pool = keys
    await _user(store, "u-admkey-lst")
    await _key(pool, "u-admkey-lst", "lst-old", "active")
    await _key(pool, "u-admkey-lst", "lst-dead", "revoked")
    await _create(store, "u-admkey-lst", "lst-new", name="deploy")

    rows = await store.list_account_keys("u-admkey-lst")

    assert [(row["key_prefix"].removeprefix(f"{_PREFIX}-"), row["name"]) for row in rows] == [
        ("lst-new", "deploy"),
        ("lst-old", None),
        ("lst-dead", None),
    ]
    assert all("key_hash" not in row for row in rows)


async def test_rotation_gives_one_key_a_new_secret_and_keeps_everything_else(keys):
    store, pool = keys
    await _user(store, "u-admkey-rot")
    await _key(pool, "u-admkey-rot", "rot-other", "active")
    await _key(pool, "u-admkey-rot", "rot-old", "active", '{"team": "ml"}')
    await _set_quota(pool, "rot-old", "9.0000", "90.0000")
    await store.update_key_settings(
        "u-admkey-rot",
        f"{_PREFIX}-rot-old",
        {"name": "eval", "budget_daily_usd": Decimal("2"), "allowed_models": ["m-a"]},
    )
    key_id = await _key_id(pool, "rot-old")
    await store.increment_user_cost("u-admkey-rot", 1.5, api_key_id=key_id)

    rotated = await store.rotate_key(
        "u-admkey-rot",
        f"{_PREFIX}-rot-old",
        new_key_hash="hash-rot-new",
        new_key_prefix=f"{_PREFIX}-rot-new",
        api_key_encrypted="cipher",
    )

    assert rotated is not None and rotated["old_key_prefix"] == f"{_PREFIX}-rot-old"
    # The same row: no revoked predecessor, no second key.
    assert rotated["id"] == key_id
    rows = await _rows(pool, "u-admkey-rot")
    assert set(rows) == {f"{_PREFIX}-rot-other", f"{_PREFIX}-rot-new"}
    assert rows[f"{_PREFIX}-rot-other"]["status"] == "active"
    assert rows[f"{_PREFIX}-rot-new"]["status"] == "active"
    assert json.loads(rows[f"{_PREFIX}-rot-new"]["metadata"]) == {"team": "ml"}
    assert (await _quotas(pool, "u-admkey-rot"))["rot-new"] == ("9.0000", "90.0000")
    listed = {row["key_prefix"]: row for row in await store.list_account_keys("u-admkey-rot")}
    new = listed[f"{_PREFIX}-rot-new"]
    assert new["id"] == key_id and new["name"] == "eval"
    assert new["budget_daily_usd"] == Decimal("2") and new["allowed_models"] == ["m-a"]
    # What it spent still counts against its budget.
    assert float(new["spent_today_usd"]) == 1.5
    # Only the new secret authenticates.
    assert await store.get_auth_context_with_spend("hash-rot-new") is not None
    assert await store.get_auth_context_with_spend("hash-rot-old") is None


async def test_rotation_of_a_key_that_is_not_active_changes_nothing(keys):
    store, pool = keys
    await _user(store, "u-admkey-rotno")
    await _key(pool, "u-admkey-rotno", "rotno-dead", "revoked")
    before = await _rows(pool, "u-admkey-rotno")

    for prefix in (f"{_PREFIX}-rotno-dead", f"{_PREFIX}-missing"):
        assert (
            await store.rotate_key(
                "u-admkey-rotno",
                prefix,
                new_key_hash="hash-rotno-new",
                new_key_prefix=f"{_PREFIX}-rotno-new",
                api_key_encrypted=None,
            )
            is None
        )
    assert await _rows(pool, "u-admkey-rotno") == before


async def test_another_accounts_key_cannot_be_renamed_or_rotated(keys):
    store, pool = keys
    await _user(store, "u-admkey-own")
    await _user(store, "u-admkey-thief")
    await _key(pool, "u-admkey-own", "own", "active")

    assert (
        await store.update_key_settings("u-admkey-thief", f"{_PREFIX}-own", {"name": "x"}) is None
    )
    assert (
        await store.rotate_key(
            "u-admkey-thief",
            f"{_PREFIX}-own",
            new_key_hash="hash-own-new",
            new_key_prefix=f"{_PREFIX}-own-new",
            api_key_encrypted=None,
        )
        is None
    )
    assert (await _rows(pool, "u-admkey-own"))[f"{_PREFIX}-own"]["status"] == "active"


# --- account-wide writes serialize with the keys being added ----------------
#
# Each test parks a create or rotation at its INSERT -- past its account lock
# and its read of the account, before its commit -- by holding an uncommitted
# row with the key_hash it is about to write. It then starts the competing
# write and lets the parked one go only once PostgreSQL reports the competing
# write blocked behind it. The order is decided by pg_blocking_pids, not by
# timing.


@asynccontextmanager
async def _parked_insert(pool: Any, key_hash: str) -> AsyncIterator[int]:
    """Hold an insert of *key_hash* open; yield the holder's backend pid."""
    async with pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute(
                "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id) "
                "VALUES ($1, $2, 'u-admkey-parker', 'u-admkey-parker')",
                key_hash,
                f"{_PREFIX}-parker",
            )
            yield await conn.fetchval("SELECT pg_backend_pid()")
        finally:
            await tx.rollback()


async def _blocked_behind(pool: Any, pid: int) -> int:
    """Wait until a backend is blocked behind *pid*; return that backend's pid."""
    async with pool.acquire() as probe:
        for _ in range(1000):
            waiter = await probe.fetchval(
                "SELECT pid FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)) LIMIT 1",
                pid,
            )
            if waiter is not None:
                return waiter
            await asyncio.sleep(0.01)
    raise AssertionError(f"no backend became blocked behind backend {pid}")


async def _while_parked(pool: Any, key_hash: str, parked: Any, competing: Any) -> None:
    """Park *parked* at its insert of *key_hash*, start *competing* behind it, finish both.

    Raises the first error either of them raised.
    """
    tasks: list[asyncio.Task[Any]] = []
    try:
        async with _parked_insert(pool, key_hash) as parker:
            tasks.append(asyncio.create_task(parked()))
            writer = await _blocked_behind(pool, parker)
            tasks.append(asyncio.create_task(competing()))
            await _blocked_behind(pool, writer)
    finally:
        outcomes = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=10
        )
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome


async def _account_with_one_key(store: Any, pool: Any, user_id: str, tag: str) -> None:
    await _user(store, user_id)
    await _key(pool, user_id, f"{tag}-old", "active")
    await _set_quota(pool, f"{tag}-old", "100.0000")


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(lambda s, uid: s.update_key(uid, quota_daily_cost_usd=10), id="admin"),
        pytest.param(lambda s, uid: s.apply_role_quota("pro", Decimal("10")), id="role"),
    ],
)
async def test_a_quota_write_reaches_a_key_created_while_it_waited(keys, write):
    """Lowering the quota must not miss the key a concurrent create is inserting."""
    store, pool = keys
    uid = "u-admkey-qcreate"
    await _account_with_one_key(store, pool, uid, "qcreate")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET role = 'pro' WHERE id = $1", uid)

    await _while_parked(
        pool,
        "hash-qcreate-new",
        lambda: _create(store, uid, "qcreate-new", inherit_account_quota=True),
        lambda: write(store, uid),
    )

    assert await _quotas(pool, uid) == {
        "qcreate-old": ("10.0000", None),
        "qcreate-new": ("10.0000", None),
    }


async def test_a_quota_write_reaches_the_key_a_rotation_issued_while_it_waited(keys):
    store, pool = keys
    uid = "u-admkey-qrot"
    await _account_with_one_key(store, pool, uid, "qrot")

    await _while_parked(
        pool,
        "hash-qrot-new",
        lambda: store.rotate_key(
            uid,
            f"{_PREFIX}-qrot-old",
            new_key_hash="hash-qrot-new",
            new_key_prefix=f"{_PREFIX}-qrot-new",
            api_key_encrypted=None,
        ),
        lambda: store.update_key(uid, quota_daily_cost_usd=10),
    )

    assert (await _quotas(pool, uid))["qrot-new"] == ("10.0000", None)


@pytest.mark.parametrize(
    "revoke",
    [
        pytest.param(lambda s, uid: s.revoke_key(uid), id="revoke"),
        pytest.param(lambda s, uid: s.suspend_user(uid), id="suspend"),
    ],
)
async def test_revoking_an_account_reaches_a_key_created_while_it_waited(keys, revoke):
    """A key a create was inserting must not outlive the revocation of its account."""
    store, pool = keys
    uid = "u-admkey-rcreate"
    await _account_with_one_key(store, pool, uid, "rcreate")

    await _while_parked(
        pool,
        "hash-rcreate-new",
        lambda: _create(store, uid, "rcreate-new", inherit_account_quota=True),
        lambda: revoke(store, uid),
    )

    assert {row["status"] for row in (await _rows(pool, uid)).values()} == {"revoked"}


async def test_a_create_that_waited_for_the_accounts_deletion_is_refused(keys):
    """A key made after the deletion would work once an administrator resumes the account."""
    store, pool = keys
    uid = "u-admkey-dcreate"
    await _account_with_one_key(store, pool, uid, "dcreate")

    async with pool.acquire() as holder:
        lock = holder.transaction()
        await lock.start()
        await _lock_account_keys(holder, uid)
        pid = await holder.fetchval("SELECT pg_backend_pid()")
        delete = asyncio.create_task(store.delete_user(uid))
        waiting = await _blocked_behind(pool, pid)
        create = asyncio.create_task(_create(store, uid, "dcreate-new"))
        await _blocked_behind(pool, waiting)
        await lock.rollback()

    await delete
    with pytest.raises(KeyOwnerSuspendedError):
        await create
    assert {row["status"] for row in (await _rows(pool, uid)).values()} == {"revoked"}


async def test_rotating_the_only_key_is_decided_under_the_account_lock(keys):
    """Legacy regenerate must not rotate a key created after it looked."""
    from serving.exceptions import AmbiguousAPIKeyError

    store, pool = keys
    uid = "u-admkey-only"
    await _account_with_one_key(store, pool, uid, "only")

    with pytest.raises(AmbiguousAPIKeyError):
        await _while_parked(
            pool,
            "hash-only-new",
            lambda: _create(store, uid, "only-new", inherit_account_quota=True),
            lambda: store.rotate_key(
                uid,
                None,
                new_key_hash="hash-only-rotated",
                new_key_prefix=f"{_PREFIX}-only-rotated",
                api_key_encrypted=None,
            ),
        )

    rows = await _rows(pool, uid)
    assert {prefix: row["status"] for prefix, row in rows.items()} == {
        f"{_PREFIX}-only-old": "active",
        f"{_PREFIX}-only-new": "active",
    }


async def test_rotating_the_only_key_replaces_it(keys):
    store, pool = keys
    uid = "u-admkey-sole"
    await _account_with_one_key(store, pool, uid, "sole")

    async def rotate() -> Any:
        return await store.rotate_key(
            uid,
            None,
            new_key_hash="hash-sole-new",
            new_key_prefix=f"{_PREFIX}-sole-new",
            api_key_encrypted=None,
        )

    rotated = await rotate()

    assert rotated is not None and rotated["old_key_prefix"] == f"{_PREFIX}-sole-old"
    assert (await _rows(pool, uid))[f"{_PREFIX}-sole-new"]["status"] == "active"
    await store.revoke_key(uid)
    assert await rotate() is None


# --- an administrator's status and expiry bind the keys an account gets -------
#
# ``update_key`` writes status and expiry to every unrevoked key as the
# account's. A key added to the account afterwards, or given a new secret, must
# not escape them: none while the keys are suspended, none that outlives the
# earliest of their expiries, and none at all once that expiry has passed.


async def _expiries(pool: Any, user_id: str) -> dict[str, datetime | None]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT key_prefix, expires_at FROM api_keys WHERE user_id = $1", user_id
        )
    return {row["key_prefix"].removeprefix(f"{_PREFIX}-"): row["expires_at"] for row in rows}


async def _set_expiry(pool: Any, name: str, expires_at: datetime | None) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET expires_at = $2 WHERE key_prefix = $1",
            f"{_PREFIX}-{name}",
            expires_at,
        )


async def _rotate(store: Any, uid: str, name: str | None, new: str) -> Any:
    """Rotate key ``{_PREFIX}-{name}`` (the only one when None) to ``{_PREFIX}-{new}``."""
    return await store.rotate_key(
        uid,
        None if name is None else f"{_PREFIX}-{name}",
        new_key_hash=f"hash-{new}",
        new_key_prefix=f"{_PREFIX}-{new}",
        api_key_encrypted=None,
    )


@pytest.mark.parametrize(
    "lift",
    [
        pytest.param(lambda s, uid: s.update_key(uid, status="active"), id="resumed"),
        pytest.param(lambda s, uid: s.revoke_key(uid), id="revoked"),
    ],
)
@pytest.mark.parametrize("inherit", [True, False], ids=["owner", "admin"])
async def test_no_key_is_added_while_the_accounts_keys_are_suspended(keys, inherit, lift):
    """Neither its owner nor an administrator adds one until the keys are resumed or revoked.

    Suspended keys do not count against the key ceiling, so each new key used
    to undo the suspension.
    """
    store, pool = keys
    uid = "u-admkey-susp"
    await _user(store, uid)
    await _key(pool, uid, "susp-old", "active")
    await store.update_key(uid, status="suspended")
    before = await _rows(pool, uid)

    with pytest.raises(AccountKeysSuspendedError):
        await _create(store, uid, "susp-new", inherit_account_quota=inherit, max_active_keys=1)

    assert await _rows(pool, uid) == before
    assert await store.has_suspended_key(uid)

    await lift(store, uid)

    assert not await store.has_suspended_key(uid)
    await _create(store, uid, "susp-after", inherit_account_quota=inherit)
    assert (await _rows(pool, uid))[f"{_PREFIX}-susp-after"]["status"] == "active"


@pytest.mark.parametrize("inherit", [True, False], ids=["owner", "admin"])
async def test_a_new_key_expires_no_later_than_the_accounts_keys(keys, inherit):
    """A key added without an expiry of its own takes the account's."""
    store, pool = keys
    uid = "u-admkey-exp"
    await _user(store, uid)
    await _key(pool, uid, "exp-old", "active")
    deadline = datetime.now(UTC) + timedelta(days=1)
    await store.update_key(uid, expires_at=deadline)

    assert not await store.has_expired_key(uid)
    await _create(store, uid, "exp-new", inherit_account_quota=inherit)

    assert (await _expiries(pool, uid))["exp-new"] == deadline
    assert await store.get_auth_context_with_spend("hash-exp-new") is not None


@pytest.mark.parametrize(
    "lift",
    [
        pytest.param(None, id="cleared"),
        pytest.param(timedelta(days=1), id="extended"),
    ],
)
@pytest.mark.parametrize("inherit", [True, False], ids=["owner", "admin"])
async def test_no_key_is_added_once_the_accounts_keys_have_expired(keys, inherit, lift):
    """Such a key would be expired from the start; none is made until the expiry is extended.

    It used to be made, and its owner shown a key listed as active that every
    request refused.
    """
    store, pool = keys
    uid = "u-admkey-expd"
    await _user(store, uid)
    await _key(pool, uid, "expd-old", "active")
    await store.update_key(uid, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    before = await _rows(pool, uid)

    for asked in (None, datetime.now(UTC) + timedelta(days=30)):
        with pytest.raises(AccountKeysExpiredError):
            await _create(store, uid, "expd-new", inherit_account_quota=inherit, expires_at=asked)

    assert await _rows(pool, uid) == before
    assert await store.has_expired_key(uid)
    assert not await store.has_suspended_key(uid)

    deadline = None if lift is None else datetime.now(UTC) + lift
    await store.update_key(uid, expires_at=deadline)

    assert not await store.has_expired_key(uid)
    await _create(store, uid, "expd-after", inherit_account_quota=inherit)
    assert (await _expiries(pool, uid))["expd-after"] == deadline
    assert await store.get_auth_context_with_spend("hash-expd-after") is not None


async def test_an_admin_key_keeps_its_own_expiry_only_when_it_comes_first(keys):
    store, pool = keys
    uid = "u-admkey-own-exp"
    await _user(store, uid)
    await _key(pool, uid, "ownexp-old", "active")
    now = datetime.now(UTC)
    deadline = now + timedelta(days=2)
    await store.update_key(uid, expires_at=deadline)
    sooner = now + timedelta(days=1)

    await _create(store, uid, "ownexp-later", expires_at=now + timedelta(days=30))
    await _create(store, uid, "ownexp-sooner", expires_at=sooner)

    expiries = await _expiries(pool, uid)
    assert (expiries["ownexp-later"], expiries["ownexp-sooner"]) == (deadline, sooner)


async def test_a_new_key_takes_the_earliest_expiry_among_the_accounts_keys(keys):
    """Keys made before this release may differ; none without an expiry lifts it.

    Revoked keys hold nothing, as for the account's status: a revoked key's
    expiry, however early, binds no key made after it.
    """
    store, pool = keys
    uid = "u-admkey-earliest"
    await _user(store, uid)
    now = datetime.now(UTC)
    for name, status, expires_at in (
        ("earliest-late", "active", now + timedelta(days=2)),
        ("earliest-soon", "active", now + timedelta(days=1)),
        ("earliest-none", "active", None),
        ("earliest-gone", "revoked", now - timedelta(days=1)),
    ):
        await _key(pool, uid, name, status)
        await _set_expiry(pool, name, expires_at)

    await _create(store, uid, "earliest-new", inherit_account_quota=True)

    assert (await _expiries(pool, uid))["earliest-new"] == now + timedelta(days=1)


async def test_an_expiry_put_off_replaces_a_sooner_one_no_live_key_carries(keys):
    """What the administrator says is recorded, not only what it changed on the keys.

    The account's live key has no expiry, as one the previous release made
    beside a recorded expiry may not: nothing on its row is put off.
    """
    store, pool = keys
    uid = "u-admkey-putoff"
    await _user(store, uid)
    await _key(pool, uid, "putoff-old", "active")
    now = datetime.now(UTC)
    await store.update_key(uid, expires_at=now + timedelta(days=1))
    await store.delete_account_key(
        uid, f"{_PREFIX}-putoff-old", new_key_daily_quota_usd=Decimal("1")
    )
    await _key(pool, uid, "putoff-beside", "active")

    await store.update_key(uid, expires_at=now + timedelta(days=9))
    await _create(store, uid, "putoff-new", inherit_account_quota=True)

    assert (await _expiries(pool, uid))["putoff-new"] == now + timedelta(days=9)


async def test_restricting_an_accounts_keys_leaves_its_monthly_quota(keys):
    """Its quota may be on its keys alone, with no record: the restriction makes none."""
    store, pool = keys
    uid = "u-admkey-quota-kept"
    await _user(store, uid)
    await _key(pool, uid, "quotakept-old", "active")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE api_keys SET quota_monthly_cost_usd = 7 WHERE user_id = $1", uid)

    await store.update_key(uid, expires_at=datetime.now(UTC) + timedelta(days=1))

    context = await store.get_auth_context_with_spend("hash-quotakept-old")
    assert context["quota_monthly_cost_usd"] == 7


async def test_no_key_is_given_a_new_secret_while_the_accounts_keys_are_suspended(keys):
    """Nor one made beside the suspended keys before this release refused that."""
    store, pool = keys
    uid = "u-admkey-rotsusp"
    await _user(store, uid)
    await _key(pool, uid, "rotsusp-held", "suspended")
    await _key(pool, uid, "rotsusp-live", "active")
    before = await _rows(pool, uid)

    for name in ("rotsusp-live", None):
        with pytest.raises(AccountKeysSuspendedError):
            await _rotate(store, uid, name, "rotsusp-new")

    assert await _rows(pool, uid) == before


async def test_a_rotated_key_expires_no_later_than_the_accounts_keys(keys):
    """A key made without the account's expiry before this release takes it with its new secret."""
    store, pool = keys
    uid = "u-admkey-rotexp"
    await _user(store, uid)
    await _key(pool, uid, "rotexp-held", "active")
    await _key(pool, uid, "rotexp-live", "active")
    deadline = datetime.now(UTC) + timedelta(days=1)
    await _set_expiry(pool, "rotexp-held", deadline)

    rotated = await _rotate(store, uid, "rotexp-live", "rotexp-new")

    assert rotated is not None
    assert (await _expiries(pool, uid))["rotexp-new"] == deadline
    assert await store.get_auth_context_with_spend("hash-rotexp-new") is not None


@pytest.mark.parametrize("beside", [False, True], ids=["its-own", "beside"])
async def test_no_key_is_given_a_new_secret_once_the_accounts_keys_have_expired(keys, beside):
    """Its new secret would be expired from the start, and the old one would stop.

    ``beside``: the key itself carries no expiry, as one made before this
    release beside the expired keys may not; the account's still holds it.
    """
    store, pool = keys
    uid = "u-admkey-rotexpd"
    await _user(store, uid)
    await _key(pool, uid, "rotexpd-live", "active")
    held = "rotexpd-held" if beside else "rotexpd-live"
    if beside:
        await _key(pool, uid, held, "active")
    await _set_expiry(pool, held, datetime.now(UTC) - timedelta(minutes=1))
    before = await _rows(pool, uid)

    with pytest.raises(AccountKeysExpiredError):
        await _rotate(store, uid, "rotexpd-live", "rotexpd-new")
    if not beside:
        # The account's only active key, as the legacy regenerate names it.
        with pytest.raises(AccountKeysExpiredError):
            await _rotate(store, uid, None, "rotexpd-new")

    assert await _rows(pool, uid) == before


@pytest.mark.parametrize("hold", ["suspended", "expired"])
async def test_a_key_the_account_does_not_hold_is_not_found_before_its_keys_are_read(keys, hold):
    """No such active key is None (a 404), not the refusal the account's other keys would earn.

    The account's keys used to be read first, so an unknown or revoked prefix
    on an account with suspended or expired keys was refused as if it existed.
    """
    store, pool = keys
    uid = "u-admkey-rotmiss"
    await _user(store, uid)
    await _key(pool, uid, "rotmiss-held", "suspended" if hold == "suspended" else "active")
    if hold == "expired":
        await _set_expiry(pool, "rotmiss-held", datetime.now(UTC) - timedelta(minutes=1))
    await _key(pool, uid, "rotmiss-gone", "revoked")
    before = await _rows(pool, uid)

    for name in ("rotmiss-unknown", "rotmiss-gone"):
        assert await _rotate(store, uid, name, "rotmiss-new") is None, name
    if hold == "suspended":
        # A suspended key is no active key either, by its prefix or as the only one.
        assert await _rotate(store, uid, "rotmiss-held", "rotmiss-new") is None
        assert await _rotate(store, uid, None, "rotmiss-new") is None
    else:
        # The account does hold this one: then its expiry refuses the rotation.
        with pytest.raises(AccountKeysExpiredError):
            await _rotate(store, uid, "rotmiss-held", "rotmiss-new")

    assert await _rows(pool, uid) == before


@asynccontextmanager
async def _row_held(pool: Any, name: str) -> AsyncIterator[int]:
    """Hold the row lock of key ``{_PREFIX}-{name}``; yield the holder's backend pid."""
    async with pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute(
                "SELECT 1 FROM api_keys WHERE key_prefix = $1 FOR UPDATE", f"{_PREFIX}-{name}"
            )
            yield await conn.fetchval("SELECT pg_backend_pid()")
        finally:
            await tx.rollback()


async def _while_updating(pool: Any, name: str, update: Any, create: Any) -> list[Any]:
    """Park *update* at key *name*'s row, past its account lock; start *create* behind it.

    Returns both outcomes, an exception as itself.
    """
    tasks: list[asyncio.Task[Any]] = []
    try:
        async with _row_held(pool, name) as holder:
            tasks.append(asyncio.create_task(update()))
            updater = await _blocked_behind(pool, holder)
            tasks.append(asyncio.create_task(create()))
            await _blocked_behind(pool, updater)
    finally:
        outcomes = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=10
        )
    return outcomes


@pytest.mark.parametrize("change", ["suspend", "expire", "expired"])
async def test_a_create_that_waited_for_an_update_takes_what_it_wrote(keys, change):
    """The account's keys are read under its lock, after the update that held it."""
    store, pool = keys
    uid = "u-admkey-race"
    await _account_with_one_key(store, pool, uid, "race")
    deadline = datetime.now(UTC) + (
        -timedelta(minutes=1) if change == "expired" else timedelta(days=1)
    )
    fields: dict[str, Any] = (
        {"status": "suspended"} if change == "suspend" else {"expires_at": deadline}
    )

    updated, created = await _while_updating(
        pool,
        "race-old",
        lambda: store.update_key(uid, **fields),
        lambda: _create(store, uid, "race-new", inherit_account_quota=True),
    )

    assert updated is None
    if change == "expire":
        assert created is None
        assert (await _expiries(pool, uid))["race-new"] == deadline
    else:
        refusal = AccountKeysSuspendedError if change == "suspend" else AccountKeysExpiredError
        assert isinstance(created, refusal)
        assert set(await _rows(pool, uid)) == {f"{_PREFIX}-race-old"}


async def test_an_expiry_that_passes_while_a_create_waits_refuses_it(keys):
    """Whether the expiry has passed is read when the key would be made.

    The create's transaction began before the expiry and waited for the account
    lock until after it: judged at that transaction's start, the key would be
    made expired from the start.
    """
    store, pool = keys
    uid = "u-admkey-lapse"
    await _account_with_one_key(store, pool, uid, "lapse")

    # The administrator's update, written as update_key writes it under the
    # account's key lock, with the expiry read from the database's clock once
    # the create waits for that lock inside its transaction. So the expiry
    # comes after the transaction began and has passed when the lock is
    # released, with no margin to guess and no clock but the database's.
    async with pool.acquire() as conn, conn.transaction():
        await _lock_account_keys(conn, uid)
        created = asyncio.create_task(_create(store, uid, "lapse-new", inherit_account_quota=True))
        try:
            waiter = await _blocked_behind(pool, await conn.fetchval("SELECT pg_backend_pid()"))
            deadline = await conn.fetchval(
                "UPDATE api_keys SET expires_at = clock_timestamp() "
                "WHERE user_id = $1 AND status <> 'revoked' RETURNING expires_at",
                uid,
            )
            began = await pool.fetchval(
                "SELECT xact_start FROM pg_stat_activity WHERE pid = $1", waiter
            )
            assert began < deadline
        except BaseException:
            created.cancel()
            raise

    with pytest.raises(AccountKeysExpiredError):
        await asyncio.wait_for(created, timeout=10)
    assert set(await _rows(pool, uid)) == {f"{_PREFIX}-lapse-old"}


# --- per-key usage: api_key_daily_cost beside the account's counter ----------


async def _key_id(pool: Any, tag: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT id FROM api_keys WHERE key_prefix = $1", f"{_PREFIX}-{tag}"
        )


async def _counters(pool: Any, user_id: str) -> tuple[Any, list[tuple[int, str, str, int]]]:
    """``(account counter, [(key_id, day, cost, requests)])`` of *user_id*."""
    async with pool.acquire() as conn:
        account = await conn.fetchrow(
            "SELECT cost_usd, requests FROM user_daily_cost WHERE user_id = $1", user_id
        )
        keys = await conn.fetch(
            "SELECT key_id, day, cost_usd, requests FROM api_key_daily_cost "
            "WHERE user_id = $1 ORDER BY key_id, day",
            user_id,
        )
    return account, [
        (row["key_id"], row["day"], str(row["cost_usd"]), row["requests"]) for row in keys
    ]


async def test_a_requests_cost_lands_on_the_account_and_on_its_key(keys):
    store, pool = keys
    uid = "u-admkey-spend"
    await _user(store, uid)
    await _key(pool, uid, "spend-a", "active")
    await _key(pool, uid, "spend-b", "active")
    a, b = await _key_id(pool, "spend-a"), await _key_id(pool, "spend-b")

    await store.increment_user_cost(uid, 0.25, day="2026-11-02", api_key_id=a)
    await store.increment_user_cost(uid, 0.5, day="2026-11-02", api_key_id=a)
    await store.increment_user_cost(uid, 1.0, day="2026-11-02", api_key_id=b)
    # Charged to the account but made with none of its keys (a grant, say).
    await store.increment_user_cost(uid, 2.0, day="2026-11-02")

    account, per_key = await _counters(pool, uid)
    assert (str(account["cost_usd"]), account["requests"]) == ("3.750000", 4)
    assert per_key == [(a, "2026-11-02", "0.750000", 2), (b, "2026-11-02", "1.000000", 1)]


async def test_the_listing_shows_what_each_key_spent_today_and_this_month(keys):
    store, pool = keys
    uid = "u-admkey-list-spend"
    await _user(store, uid)
    await _key(pool, uid, "lspend-a", "active")
    await _key(pool, uid, "lspend-b", "active")
    a = await _key_id(pool, "lspend-a")
    async with pool.acquire() as conn:
        today, month_start, last_month = await conn.fetchrow(
            "SELECT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD'), "
            "to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD'), "
            "to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC') - interval '1 day', "
            "'YYYY-MM-DD')"
        )
    await store.increment_user_cost(uid, 1.5, day=today, api_key_id=a)
    if month_start != today:
        await store.increment_user_cost(uid, 2.0, day=month_start, api_key_id=a)
    await store.increment_user_cost(uid, 40.0, day=last_month, api_key_id=a)

    listed = {row["key_prefix"]: row for row in await store.list_account_keys(uid)}

    spent_a = listed[f"{_PREFIX}-lspend-a"]
    assert float(spent_a["spent_today_usd"]) == 1.5
    assert float(spent_a["spent_month_usd"]) == (1.5 if month_start == today else 3.5)
    spent_b = listed[f"{_PREFIX}-lspend-b"]
    assert (float(spent_b["spent_today_usd"]), float(spent_b["spent_month_usd"])) == (0.0, 0.0)


async def test_removing_keys_removes_their_counters(keys):
    store, pool = keys
    uid = "u-admkey-purge"
    await _user(store, uid)
    await _key(pool, uid, "purge-a", "active")
    await store.increment_user_cost(
        uid, 1.0, day="2026-11-02", api_key_id=await _key_id(pool, "purge-a")
    )

    await store.revoke_key(uid, hard_delete=True)

    assert (await _counters(pool, uid))[1] == []


async def test_a_hard_delete_erases_the_accounts_key_counters(keys):
    store, pool = keys
    uid = "u-admkey-erase"
    await _user(store, uid)
    await _key(pool, uid, "erase-a", "active")
    await store.increment_user_cost(
        uid, 1.0, day="2026-11-02", api_key_id=await _key_id(pool, "erase-a")
    )
    await store.delete_user(uid)

    wiped = await store.hard_delete_user(uid, claim_token=await store.begin_hard_delete_user(uid))

    assert wiped["api_key_daily_cost"] == 1
    assert (await _counters(pool, uid))[1] == []


async def test_a_hard_delete_erases_what_only_the_account_row_holds(keys):
    # The purge names none of these tables: their foreign keys carry it.
    store, pool = keys
    uid, org, tag = "u-admkey-links", "o-admkey-links", "t-admkey-links"
    await _user(store, uid)
    tables = ("user_identities", "org_memberships", "user_tag_members")
    async with pool.acquire() as conn:
        await conn.execute("INSERT INTO orgs (id, name) VALUES ($1, 'Example')", org)
        await conn.execute("INSERT INTO user_tags (name) VALUES ($1)", tag)
        try:
            await conn.execute(
                "INSERT INTO user_identities (id, user_id, provider_id, issuer, subject) "
                "VALUES ('i-admkey-links', $1, 'idp', 'https://idp.example.edu', 'sub')",
                uid,
            )
            await conn.execute(
                "INSERT INTO org_memberships (user_id, organization_id) VALUES ($1, $2)", uid, org
            )
            await conn.execute(
                "INSERT INTO user_tag_members (user_id, tag, source) VALUES ($1, $2, 'manual')",
                uid,
                tag,
            )
            await store.delete_user(uid)
            await store.hard_delete_user(uid, claim_token=await store.begin_hard_delete_user(uid))

            left = {
                table: await conn.fetchval(f"SELECT COUNT(*) FROM {table} WHERE user_id = $1", uid)
                for table in tables
            }
        finally:
            await conn.execute("DELETE FROM orgs WHERE id = $1", org)
            await conn.execute("DELETE FROM user_tags WHERE name = $1", tag)
    assert left == dict.fromkeys(tables, 0)


# --- a key's own limits (P2a) ------------------------------------------------


async def test_key_settings_change_only_what_is_sent(keys):
    store, pool = keys
    uid = "u-admkey-set"
    await _user(store, uid)
    await _key(pool, uid, "set", "active")
    prefix = f"{_PREFIX}-set"

    before, after = await store.update_key_settings(
        uid, prefix, {"name": "ci", "budget_daily_usd": Decimal("5")}
    )
    assert before == {
        "name": None,
        "budget_daily_usd": None,
        "budget_monthly_usd": None,
        "allowed_models": None,
    }
    assert after == {
        "name": "ci",
        "budget_daily_usd": Decimal("5.0000"),
        "budget_monthly_usd": None,
        "allowed_models": None,
    }

    _, after = await store.update_key_settings(uid, prefix, {"allowed_models": ["m-a", "m-b"]})
    assert after["name"] == "ci" and after["budget_daily_usd"] == Decimal("5")
    assert after["allowed_models"] == ["m-a", "m-b"]

    _, after = await store.update_key_settings(uid, prefix, {"budget_daily_usd": None})
    assert after["budget_daily_usd"] is None and after["allowed_models"] == ["m-a", "m-b"]


async def test_key_settings_reach_neither_a_revoked_key_nor_other_columns(keys):
    store, pool = keys
    uid = "u-admkey-setno"
    await _user(store, uid)
    await _key(pool, uid, "setno-dead", "revoked")
    await _key(pool, uid, "setno", "active")

    assert await store.update_key_settings(uid, f"{_PREFIX}-setno-dead", {"name": "x"}) is None
    for bad in ({}, {"status": "active"}, {"quota_daily_cost_usd": 1}):
        with pytest.raises(ValueError):
            await store.update_key_settings(uid, f"{_PREFIX}-setno", bad)


async def test_the_auth_lookup_carries_a_budgeted_keys_spend(keys):
    store, pool = keys
    uid = "u-admkey-spend"
    await _user(store, uid)
    await _key(pool, uid, "spend-a", "active")
    await _key(pool, uid, "spend-b", "active")
    key_a, key_b = await _key_id(pool, "spend-a"), await _key_id(pool, "spend-b")
    now = datetime.now(UTC)
    today = now.strftime("%Y-%m-%d")
    month_start = now.replace(day=1)
    last_month = (month_start - timedelta(days=1)).strftime("%Y-%m-%d")
    for key_id in (key_a, key_b):
        await store.increment_user_cost(uid, 2.0, day=today, api_key_id=key_id)
        await store.increment_user_cost(uid, 7.0, day=last_month, api_key_id=key_id)
        if month_start.strftime("%Y-%m-%d") != today:
            await store.increment_user_cost(
                uid, 3.0, day=month_start.strftime("%Y-%m-%d"), api_key_id=key_id
            )
    earlier = 0.0 if month_start.strftime("%Y-%m-%d") == today else 3.0
    await store.update_key_settings(
        uid, f"{_PREFIX}-spend-a", {"budget_monthly_usd": Decimal("100")}
    )

    budgeted = await store.get_auth_context_with_spend("hash-spend-a")
    unbudgeted = await store.get_auth_context_with_spend("hash-spend-b")

    assert float(budgeted["key_spent_today_usd"]) == 2.0
    assert float(budgeted["key_spent_month_usd"]) == 2.0 + earlier
    assert budgeted["budget_monthly_usd"] == Decimal("100")
    assert budgeted["key_prefix"] == f"{_PREFIX}-spend-a"
    # No budget, no counter read.
    assert float(unbudgeted["key_spent_today_usd"]) == 0.0
    assert float(unbudgeted["key_spent_month_usd"]) == 0.0
    assert await store.get_key_spend(key_b) == (2.0, 2.0 + earlier)


async def test_the_auth_lookup_carries_the_months_spend_under_a_monthly_quota(keys):
    """The account's month, summed as the console sums it, read only under a monthly quota."""
    store, pool = keys
    capped, uncapped = "u-admkey-month", "u-admkey-nomonth"
    now = datetime.now(UTC)
    today = now.strftime("%Y-%m-%d")
    month_start = now.replace(day=1).strftime("%Y-%m-%d")
    last_month = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m-%d")
    for uid, name in ((capped, "month"), (uncapped, "nomonth")):
        await _user(store, uid)
        await _key(pool, uid, name, "active")
        await store.increment_user_cost(uid, 2.0, day=today)
        await store.increment_user_cost(uid, 7.0, day=last_month)
        if month_start != today:
            await store.increment_user_cost(uid, 3.0, day=month_start)
    earlier = 0.0 if month_start == today else 3.0
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET quota_monthly_cost_usd = 50 WHERE user_id = $1", capped
        )

    with_quota = await store.get_auth_context_with_spend("hash-month")
    without = await store.get_auth_context_with_spend("hash-nomonth")

    assert with_quota["quota_monthly_cost_usd"] == Decimal("50")
    assert float(with_quota["account_spent_month_usd"]) == 2.0 + earlier
    assert float(with_quota["account_spent_month_usd"]) == await store.get_user_cost_period(
        capped, "month"
    )
    assert float(with_quota["cost_usd"]) == 2.0
    # No monthly quota, no month read.
    assert without["quota_monthly_cost_usd"] is None
    assert float(without["account_spent_month_usd"]) == 0.0
    # The identity-only lookup and the grant door's carry the quota too.
    identity = await store.get_auth_context_by_key_hash("hash-month")
    assert identity["quota_monthly_cost_usd"] == Decimal("50")
    rows = await store.get_quota_context_for_user(capped)
    assert [row["quota_monthly_cost_usd"] for row in rows] == [Decimal("50")]


async def test_the_listing_lookup_carries_the_allowlist(keys):
    store, pool = keys
    uid = "u-admkey-light"
    await _user(store, uid)
    await _key(pool, uid, "light", "active")
    await store.update_key_settings(uid, f"{_PREFIX}-light", {"allowed_models": ["m-a"]})

    row = await store.get_auth_context_lightweight("hash-light")
    listed = (await store.list_account_keys(uid))[0]

    assert row["allowed_models"] == ["m-a"]
    assert listed["allowed_models"] == ["m-a"]


async def test_the_cache_drops_cached_contexts_when_a_limit_changes(keys):
    store, pool = keys
    uid = "u-admkey-cache"
    await _user(store, uid)
    await _key(pool, uid, "cache", "active")
    cached = CachedOperationalStore(store, InMemoryCache())

    assert (await cached.get_auth_context_lightweight("hash-cache"))["allowed_models"] is None
    await cached.update_key_settings(uid, f"{_PREFIX}-cache", {"allowed_models": ["m-a"]})

    assert (await cached.get_auth_context_lightweight("hash-cache"))["allowed_models"] == ["m-a"]


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        # As the exchange writes it (serving.utils.key_authorization.key_metadata).
        (
            {"created_by": "api_key_authorization", "callback_host": "agent.example.org"},
            "agent.example.org",
        ),
        # A host alone proves nothing: only the exchange's own mark counts.
        ({"callback_host": "agent.example.org"}, None),
        ({"created_by": "console", "callback_host": "agent.example.org"}, None),
        ({"created_by": "api_key_authorization"}, None),
        (None, None),
    ],
)
async def test_every_auth_lookup_names_the_application_that_created_the_key(
    keys, metadata, expected
):
    """A model reserved for an application is served to its keys only (serving.reserved_models)."""
    store, pool = keys
    uid = "u-admkey-app"
    await _user(store, uid)
    await _key(pool, uid, "app", "active", None if metadata is None else json.dumps(metadata))

    lookups = (
        store.get_auth_context_by_key_hash,
        store.get_auth_context_with_spend,
        store.get_auth_context_lightweight,
    )
    for lookup in lookups:
        row = await lookup("hash-app")
        assert row is not None and row["key_application"] == expected, lookup.__name__


_APPLICATION = {"created_by": "api_key_authorization", "callback_host": "agent.example.org"}


@pytest.mark.parametrize(
    ("given", "app_key", "other_key"),
    [
        (
            {"team": "ml"},
            {**_APPLICATION, "team": "ml"},
            {"team": "ml"},
        ),
        # Clearing the metadata keeps the binding, and nothing else.
        (None, _APPLICATION, None),
        # Not set by the account-wide write, and not changed on the key that has it.
        (
            {"created_by": "api_key_authorization", "callback_host": "evil.example", "x": 1},
            {**_APPLICATION, "x": 1},
            {"x": 1},
        ),
    ],
    ids=["replace", "clear", "forged"],
)
async def test_an_account_wide_metadata_write_keeps_each_keys_application(
    keys, given, app_key, other_key
):
    """``PATCH /admin/api-keys/{user_id}`` writes one metadata to every live key.

    The key an application created keeps naming it, and no other key comes to.
    """
    store, pool = keys
    uid = "u-admkey-appmeta"
    await _user(store, uid)
    await _key(pool, uid, "appmeta-app", "active", json.dumps({**_APPLICATION, "old": True}))
    await _key(pool, uid, "appmeta-other", "active", json.dumps({"old": True}))

    await store.update_key(uid, metadata=given)

    rows = await _rows(pool, uid)

    def stored(name: str) -> Any:
        value = rows[f"{_PREFIX}-{name}"]["metadata"]
        return None if value is None else json.loads(value)

    assert stored("appmeta-app") == app_key
    assert stored("appmeta-other") == other_key
    app = await store.get_auth_context_with_spend("hash-appmeta-app")
    other = await store.get_auth_context_with_spend("hash-appmeta-other")
    assert app is not None and app["key_application"] == "agent.example.org"
    assert other is not None and other["key_application"] is None
