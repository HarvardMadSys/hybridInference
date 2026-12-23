"""The admin Users filters and the audit log against real SQL.

``list_users`` builds one WHERE clause from many optional filters, each adding
its own numbered placeholders, and the count and the page must apply the same
one. The admin routes are tested with the store mocked; the filters below had
never run against PostgreSQL. Every query here also passes ``search`` for this
file's e-mail domain, so rows other tests leave in the shared database never
count.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio

from serving.audit import AuditActor, AuditTarget
from serving.config import settings as settings_module
from serving.storage import user_usage_rollup
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

_ADMIN = AuditActor.admin("u-adml-admin", "203.0.113.9")

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

_DOMAIN = "adml.test"


@pytest_asyncio.fixture
async def admin_store():
    pool = await postgres.create_pool(min_size=1, max_size=5)
    store = PostgresOperationalStore(pool)
    await store.initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM api_logs WHERE request_id LIKE 'req-adml-%'")
            await conn.execute("DELETE FROM user_daily_cost WHERE user_id LIKE 'u-adml-%'")
            await conn.execute("DELETE FROM api_keys WHERE key_prefix LIKE 'sk-adml%'")
            await conn.execute("DELETE FROM users WHERE id LIKE 'u-adml-%'")
            await conn.execute("DELETE FROM admin_audit_log WHERE action LIKE 'itest.%'")

    await _wipe()
    try:
        yield store, pool
    finally:
        await _wipe()
        await pool.close()


async def _user(store: PostgresOperationalStore, name: str, status: str = "active") -> str:
    user_id = f"u-adml-{name}"
    await store.create_user(
        user_id=user_id, email=f"{name}@{_DOMAIN}", password_hash="x", status=status
    )
    return user_id


async def _key(
    pool: Any, user_id: str, quota: Decimal | None, status: str = "active", tag: str = ""
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, "
            "quota_daily_cost_usd, status) VALUES ($1, $2, $3, $3, $4, $5)",
            f"hash-{user_id}{tag}",
            f"sk-adml-{user_id[7:]}{tag}",
            user_id,
            quota,
            status,
        )


_seq = iter(range(10**6))


async def _spend(pool: Any, user_id: str, cost: str, at: datetime) -> None:
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO api_logs (request_id, model_id, provider, timestamp, user_id, cost_usd) "
            "VALUES ($1, 'm', 'p', $2, $3, $4)",
            f"req-adml-{next(_seq)}",
            at,
            user_id,
            Decimal(cost),
        )
        # A row written straight into a past day: drop whatever the daily
        # rollup stored for it, as a delete does, or the list's spend reads the
        # stored day (left by any earlier test that started the app) instead.
        await user_usage_rollup.invalidate_days(conn, [at.astimezone(UTC).date()])


async def _daily(pool: Any, user_id: str, days_ago: int, cost: str) -> None:
    day = (datetime.now(UTC).date() - timedelta(days=days_ago)).isoformat()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO user_daily_cost (user_id, day, cost_usd, requests) VALUES ($1, $2, $3, 1)",
            user_id,
            day,
            Decimal(cost),
        )


async def _listed(store: PostgresOperationalStore, **filters: Any) -> tuple[int, list[str]]:
    total, rows, _counts = await store.list_users(search=_DOMAIN, **filters)
    return total, [row["id"].removeprefix("u-adml-") for row in rows]


def _now() -> datetime:
    return datetime.now(UTC)


def _start_of_month() -> datetime:
    now = _now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def test_role_filter_lists_one_tier_and_counts_every_tier(admin_store):
    store, pool = admin_store
    await _user(store, "plain")
    boss = await _user(store, "boss")
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET role = 'admin' WHERE id = $1", boss)

    total, names = await _listed(store, role="admin")
    assert (total, names) == (1, ["boss"])

    # Counts cover every account, not the filtered page, and stay present when
    # the page itself is narrowed to one tier.
    _total, rows, counts = await store.list_users(search=_DOMAIN, role="free")
    assert [row["id"] for row in rows] == ["u-adml-plain"]
    assert all(row["role"] == "free" for row in rows)
    roles = counts["roles"]
    assert set(roles) == {"free", "pro", "internal", "admin"}
    assert roles["admin"] >= 1
    assert roles["free"] >= 1


async def test_service_account_filter_lists_them_and_counts_them(admin_store):
    store, pool = admin_store
    await _user(store, "person")
    bot = await _user(store, "bot")
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET role = 'pro', is_service_account = TRUE WHERE id = $1", bot
        )

    assert await _listed(store, service_account=True) == (1, ["bot"])
    assert await _listed(store, service_account=False) == (1, ["person"])
    # It narrows a tier too, and the count covers every account regardless.
    assert await _listed(store, role="pro", service_account=True) == (1, ["bot"])
    _total, _rows, counts = await store.list_users(search=_DOMAIN, role="free")
    assert counts["service_accounts"] >= 1
    assert set(counts["roles"]) == {"free", "pro", "internal", "admin"}


async def test_quota_state_default_and_custom_read_the_active_key(admin_store):
    store, pool = admin_store
    await _key(pool, await _user(store, "inherits"), None)
    await _key(pool, await _user(store, "custom"), Decimal("5"))
    await _user(store, "keyless")
    # Only the live key decides: an old revoked key without a quota does not.
    switched = await _user(store, "switched")
    await _key(pool, switched, None, status="revoked", tag="-old")
    await _key(pool, switched, Decimal("5"))

    assert await _listed(store, quota_state="default") == (1, ["inherits"])
    total, custom = await _listed(store, quota_state="custom")
    assert (total, sorted(custom)) == (2, ["custom", "switched"])


async def test_near_and_over_compare_todays_spend_with_the_daily_quota(admin_store):
    """>= 80% is near, >= 100% over; yesterday's spend and an unset quota count for nothing."""
    store, pool = admin_store
    for name, quota, today, yesterday in [
        ("under", "10", "7.99", "0"),
        ("near", "10", "8.00", "0"),
        ("over", "10", "10.00", "0"),
        ("yesterday", "10", "0", "50"),
        ("unlimited", None, "500", "0"),
    ]:
        user_id = await _user(store, name)
        await _key(pool, user_id, Decimal(quota) if quota else None)
        if today != "0":
            await _spend(pool, user_id, today, _now())
        if yesterday != "0":
            await _spend(pool, user_id, yesterday, _now() - timedelta(days=1, hours=1))

    _, near = await _listed(store, quota_state="near")
    _, over = await _listed(store, quota_state="over")

    assert sorted(near) == ["near", "over"]
    assert over == ["over"]


async def test_min_cost_month_counts_only_this_utc_month(admin_store):
    store, pool = admin_store
    this_month = await _user(store, "thismonth")
    last_month = await _user(store, "lastmonth")
    await _spend(pool, this_month, "3", _start_of_month() + timedelta(seconds=1))
    await _spend(pool, this_month, "2", _now())
    await _spend(pool, last_month, "100", _start_of_month() - timedelta(seconds=1))

    assert await _listed(store, min_cost_month=Decimal("5")) == (1, ["thismonth"])
    assert await _listed(store, min_cost_month=Decimal("5.01")) == (0, [])


async def test_anomaly_needs_history_a_dollar_and_five_times_the_average(admin_store):
    store, pool = admin_store
    cases = {
        # name: (status, today, prior days' costs)
        "spike": ("active", "10", ["1", "2", "3"]),  # avg 2 -> 10 >= 5x
        "steady": ("active", "9.99", ["2", "2", "2"]),  # 9.99 < 5x2
        "new": ("active", "10", ["1", "1"]),  # two days of history only
        "cheap": ("active", "0.99", ["0.01", "0.01", "0.01"]),  # under $1 today
        "suspended": ("suspended", "10", ["1", "1", "1"]),  # active users only
    }
    for name, (status, today, prior) in cases.items():
        user_id = await _user(store, name, status=status)
        await _daily(pool, user_id, 0, today)
        for days_ago, cost in enumerate(prior, start=1):
            await _daily(pool, user_id, days_ago, cost)
    # Older than the 7-day window: must not count as history.
    await _daily(pool, "u-adml-new", 8, "1")

    assert await _listed(store, anomaly=True) == (1, ["spike"])


async def test_cost_sorts_order_the_whole_filtered_set(admin_store):
    store, pool = admin_store
    low = await _user(store, "low")
    high = await _user(store, "high")
    await _user(store, "idle")
    await _spend(pool, low, "1", _now())
    await _spend(pool, low, "50", _start_of_month() - timedelta(days=40))
    await _spend(pool, high, "20", _now())

    _, by_month = await _listed(store, sort_by="cost_month")
    total, by_alltime, _ = await store.list_users(search=_DOMAIN, sort_by="cost_alltime", limit=1)

    assert by_month[:2] == ["high", "low"]
    assert total == 3
    # All time, the old spend puts "low" first even on a one-row page.
    assert [row["id"] for row in by_alltime] == [low]
    assert by_alltime[0]["usage_alltime"] == Decimal("51")


async def test_search_takes_wildcards_and_surrounding_spaces_literally(admin_store):
    store, pool = admin_store
    for name in ["john_doe", "john.doe", "johnxdoe", "50%off", "50-off"]:
        await _user(store, name)
    # The key prefixes differ from the ids, so each is found by its own.
    async with pool.acquire() as conn:
        for name, prefix in [("john.doe", "sk-adml_k"), ("johnxdoe", "sk-admlxk")]:
            await conn.execute(
                "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, status) "
                "VALUES ($1, $2, $3, $3, 'active')",
                f"hash-{prefix}",
                prefix,
                f"u-adml-{name}",
            )

    async def found(search: str) -> tuple[int, list[str]]:
        total, rows, _counts = await store.list_users(search=search)
        return total, sorted(row["id"].removeprefix("u-adml-") for row in rows)

    assert await found(f"john_doe@{_DOMAIN}") == (1, ["john_doe"])
    assert await found(f"50%off@{_DOMAIN}") == (1, ["50%off"])
    # The prefix matches, on the id and on an active key.
    assert await found("u-adml-john_") == (1, ["john_doe"])
    assert await found("sk-adml_") == (1, ["john.doe"])
    # A backslash is a character too, not the start of an escape.
    assert await found(f"john\\_doe@{_DOMAIN}") == (0, [])

    assert await found(f" john_doe@{_DOMAIN}\t") == (1, ["john_doe"])


async def test_filters_combine_and_the_count_matches_the_page(admin_store):
    """Filters that each add placeholders, together, with a page smaller than the total."""
    store, pool = admin_store
    for index in range(3):
        user_id = await _user(store, f"combo{index}")
        await _key(pool, user_id, Decimal("10"))
        await _spend(pool, user_id, "9", _now())
    await _key(pool, await _user(store, "combo-suspended", status="suspended"), Decimal("10"))

    total, page = await _listed(
        store,
        status="active",
        quota_state="near",
        min_cost_today=Decimal("9"),
        min_cost_month=Decimal("9"),
        limit=2,
        offset=1,
    )

    assert total == 3
    assert len(page) == 2 and set(page) <= {"combo0", "combo1", "combo2"}


# --- audit log --------------------------------------------------------------


async def test_audit_log_filters_by_action_and_target_and_pages_newest_first(admin_store):
    store, _pool = admin_store
    for action, target in [
        ("itest.suspend", "u-adml-a"),
        ("itest.suspend", "u-adml-b"),
        ("itest.approve", "u-adml-a"),
        ("itest.suspend", "u-adml-a"),
    ]:
        await store.log_admin_action(action=action, actor=_ADMIN, target=AuditTarget.user(target))

    total, rows = await store.list_audit_log(action="itest.suspend", target_user_id="u-adml-a")
    assert total == 2
    assert {(row["action"], row["target_user_id"]) for row in rows} == {
        ("itest.suspend", "u-adml-a")
    }

    total, first = await store.list_audit_log(action="itest.suspend", limit=1)
    _, rest = await store.list_audit_log(action="itest.suspend", limit=5, offset=1)
    assert total == 3 and len(first) == 1 and len(rest) == 2
    stamps = [row["timestamp"] for row in first + rest]
    assert stamps == sorted(stamps, reverse=True)

    total, rows = await store.list_audit_log(target_user_id="u-adml-b")
    assert (total, [row["action"] for row in rows]) == (1, ["itest.suspend"])


async def test_audit_actions_lists_each_recorded_action_once_sorted(admin_store):
    store, _pool = admin_store
    # Only itest.* actions, which the fixture wipes: rows left in the shared
    # database would show up in other tests' audit queries.
    for action in ["itest.z.update", "itest.config.update", "itest.z.update", "itest.approve"]:
        await store.log_admin_action(action=action, actor=_ADMIN)

    actions = await store.list_audit_actions()

    assert actions == sorted(set(actions))
    assert {"itest.z.update", "itest.config.update", "itest.approve"} <= set(actions)


# --- batch approval -----------------------------------------------------------


async def test_approve_users_approves_only_the_users_still_pending(admin_store):
    store, pool = admin_store
    first = await _user(store, "bap-1", status="pending_approval")
    second = await _user(store, "bap-2", status="pending_approval")
    active = await _user(store, "bap-active")
    rejected = await _user(store, "bap-rejected", status="rejected")

    rows = await store.approve_users(
        [first, active, "u-adml-bap-missing", second, rejected],
        admin_id="itest-admin",
        note="cohort",
    )

    assert sorted((row["id"], row["email"]) for row in rows) == [
        (first, f"bap-1@{_DOMAIN}"),
        (second, f"bap-2@{_DOMAIN}"),
    ]
    async with pool.acquire() as conn:
        stored = {
            row["id"]: row
            for row in await conn.fetch(
                "SELECT id, status, reviewed_by, approval_note, reviewed_at FROM users "
                "WHERE id = ANY($1::text[])",
                [first, second, active, rejected],
            )
        }
    for user_id in (first, second):
        assert stored[user_id]["status"] == "active"
        assert stored[user_id]["reviewed_by"] == "itest-admin"
        assert stored[user_id]["approval_note"] == "cohort"
        assert stored[user_id]["reviewed_at"] is not None
    # An account that was not pending keeps its status and gets no review.
    assert (stored[active]["status"], stored[active]["reviewed_by"]) == ("active", None)
    assert (stored[rejected]["status"], stored[rejected]["reviewed_by"]) == ("rejected", None)

    # Nobody is pending any more, and an empty list writes nothing.
    assert await store.approve_users([first, second], admin_id="itest-admin") == []
    assert await store.approve_users([], admin_id="itest-admin") == []


async def test_approve_users_leaves_pending_each_account_approved_with_a_role(
    admin_store, monkeypatch
):
    """Approving one gives it a role above free, which an administrator confirms one at a time.

    An address in ADMIN_EMAILS, compared as the gateway compares it, is made an
    administrator at its next sign-in.
    """
    store, pool = admin_store
    monkeypatch.setattr(settings_module.settings, "admin_emails", f"x@{_DOMAIN}, Listed@{_DOMAIN}")
    free = await _user(store, "bap-free", status="pending_approval")
    listed = await _user(store, "listed", status="pending_approval")
    no_email = "u-adml-bap-no-email"
    await store.create_user(
        user_id=no_email,
        email=None,
        login_name="adml-no-email",
        password_hash="x",
        status="pending_approval",
    )
    with_roles = []
    for role in ("pro", "internal", "admin"):
        user_id = await _user(store, f"bap-{role}", status="pending_approval")
        await store.update_user_fields(user_id, role=role)
        with_roles.append(user_id)

    rows = await store.approve_users(
        [free, listed, no_email, *with_roles], admin_id="itest-admin", note="cohort"
    )

    assert sorted((row["id"], row["role"]) for row in rows) == [
        (free, "free"),
        (no_email, "free"),
    ]
    async with pool.acquire() as conn:
        left = await conn.fetch(
            "SELECT status, reviewed_by FROM users WHERE id = ANY($1::text[])",
            [listed, *with_roles],
        )
    assert len(left) == 4
    assert {(row["status"], row["reviewed_by"]) for row in left} == {("pending_approval", None)}
