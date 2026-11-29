"""Organizations in the real store: the store, accounts, organizations with their
connections, API keys, sign-ins, the audit trail, and a check that a task waits for the
membership lock.

They lived in
``tests/integration/serving/storage/test_organizations_store_postgres.py``, which other
test modules imported. Imported from a test module, the helpers loaded a second copy of
it; from here there is one.
"""

from __future__ import annotations

import asyncio
import secrets
from decimal import Decimal

import pytest_asyncio

from serving.audit import AuditActor
from serving.storage import organizations as orgs
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

PLATFORM = AuditActor.admin("u-org-root", "192.0.2.10")


ORG_ADMIN = AuditActor.user("u-org-admin", "192.0.2.20")


@pytest_asyncio.fixture
async def store():
    pool = await postgres.create_pool(min_size=1, max_size=4)
    store = PostgresOperationalStore(pool)
    await store.initialize()

    async def _wipe() -> None:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM admin_audit_log WHERE organization_id LIKE 'o-itest-%' "
                "OR target_user_id LIKE 'u-org-%' OR actor_id LIKE 'u-org-%'"
            )
            await conn.execute("DELETE FROM orgs WHERE id LIKE 'o-itest-%'")
            await conn.execute("DELETE FROM spend_counters WHERE scope_id LIKE 'o:o-itest-%'")
            await conn.execute("DELETE FROM api_logs WHERE user_id LIKE 'u-org-%'")
            await conn.execute("DELETE FROM user_daily_cost WHERE user_id LIKE 'u-org-%'")
            await conn.execute("DELETE FROM api_keys WHERE user_id LIKE 'u-org-%'")
            # No foreign key takes a session away with its account.
            await conn.execute("DELETE FROM auth_sessions WHERE user_id LIKE 'u-org-%'")
            await conn.execute("DELETE FROM users WHERE id LIKE 'u-org-%'")

    await _wipe()
    try:
        yield store, pool
    finally:
        await _wipe()
        await pool.close()


async def _account(store, name: str, *, status: str = "active", role: str = "free") -> str:
    user_id = f"u-org-{name}"
    await store.create_user(
        user_id=user_id,
        email=f"{name}@org-itest.example.edu",
        password_hash=None,
        user_name=name.title(),
        email_verified=True,
        status=status,
    )
    if role != "free":
        await store.update_user_fields(user_id, role=role)
    return user_id


def _only(*user_ids: str):
    """The rule of a connection that makes exactly *user_ids* members."""
    return lambda _identities: list(user_ids)


async def _organization(store, name: str, *connections, limit=None) -> str:
    """An organization; *connections* pairs each provider id with its members."""
    organization_id = f"o-itest-{name}"
    outcome, _added = await store.create_organization(
        organization_id=organization_id,
        name=f"Itest {name}",
        monthly_limit_usd=limit,
        connections=[(provider_id, _only(*user_ids)) for provider_id, user_ids in connections],
        actor=PLATFORM,
    )
    assert outcome == orgs.CREATED
    return organization_id


async def _audit(pool, organization_id: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT action, actor_type, actor_id, target_type, target_id, target_user_id, "
            "details::text AS details FROM admin_audit_log "
            "WHERE organization_id = $1 ORDER BY id",
            organization_id,
        )
    return [dict(row) for row in rows]


async def _waits_for_the_other(pool, task: asyncio.Task) -> bool:
    """Whether *task* comes to wait for the membership lock, rather than to its end."""
    for _ in range(500):
        if task.done():
            return False
        async with pool.acquire() as conn:
            waiting = await conn.fetchval(
                "SELECT 1 FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
                "WHERE l.locktype = 'advisory' AND NOT l.granted "
                "AND d.datname = current_database()"
            )
        if waiting:
            return True
        await asyncio.sleep(0.01)
    return False


def _sign_in(op_store, kind: str, name: str, provider_id: str):
    """A sign-in that makes account *name* (``first``) or links it (``link``)."""
    identity = {
        "identity_id": f"i-org-{name}",
        "provider_id": provider_id,
        "issuer": f"https://{provider_id}.example.edu",
        "subject": f"sub-{name}",
    }
    if kind == "link":
        return op_store.link_user_identity(
            user_id=f"u-org-{name}", email=f"{name}@org-itest.example.edu", **identity
        )
    return op_store.create_sso_user(
        user_id=f"u-org-{name}",
        email=f"{name}@org-itest.example.edu",
        user_name=name,
        role="free",
        status="active",
        **identity,
    )


async def _key(store, user_id: str, **quota) -> int:
    token = secrets.token_hex(8)
    row = await store.create_key(
        key_hash=f"hash-{token}",
        key_prefix=f"hyi-{token[:8]}",
        user_id=user_id,
        account_id=user_id,
        quota_daily_cost_usd=Decimal("50"),
        **quota,
    )
    return row["id"]


async def _key_hash(pool, key_id: int) -> str:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT key_hash FROM api_keys WHERE id = $1", key_id)
