"""The batch API against PostgreSQL and real workers: the pool, the owner of the batches,
the batch settings, pricing and scheduler timings, and a wait for a condition.

They lived in
``tests/integration/serving/servers/routers/test_batch_expansion_http_postgres.py``,
which other test modules imported. Imported from a test module, the helpers loaded a
second copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
import hmac
import time
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio

from serving.batch import config as batch_config_module, webhooks
from serving.batch.scheduler import SchedulerTimings
from serving.config.settings import get_settings
from serving.servers import auth as auth_module
from serving.storage.batch_store import BatchStore
from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres


def signed_with(secret: str, headers: dict[str, str], body: bytes) -> bool:
    """Whether a webhook delivery is signed with *secret*, checked as its receiver would."""
    try:
        timestamp = int(headers["webhook-timestamp"])
    except (KeyError, ValueError):
        return False
    if abs(time.time() - timestamp) > 300:
        return False
    expected = webhooks.sign(secret, headers.get("webhook-id", ""), timestamp, body)
    offered = headers.get("webhook-signature", "").split()
    return any(hmac.compare_digest(expected, candidate) for candidate in offered)


_PRICING = {
    "prompt": "1",
    "completion": "2",
    "input_cache_reads": "0",
    "input_cache_writes": "0",
    "image": "0",
    "request": "0",
}


_TIMINGS = SchedulerTimings(
    poll_seconds=0.02,
    idle_poll_seconds=0.05,
    sweep_seconds=0.2,
    heartbeat_seconds=0.2,
    lease_seconds=10,
    max_attempts=3,
    backoff_base_seconds=0.01,
    backoff_cap_seconds=0.02,
    slot_retry_seconds=0.05,
    owner_retry_seconds=0.05,
    stop_grace_seconds=1.0,
    work_lease_seconds=10,
    webhook_poll_seconds=0.05,
)


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=2, max_size=16)
    try:
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def owner(pool):
    tag = uuid.uuid4().hex[:10]
    user_id, key_hash = f"u-bxhttp-{tag}", f"hash-bxhttp-{tag}"
    op_store = PostgresOperationalStore(pool)
    await op_store.create_user(
        user_id=user_id, email=f"{tag}@bxhttp.test", password_hash="x", email_verified=True
    )
    await op_store.update_user_fields(user_id, role="internal")
    await op_store.create_key(
        key_hash=key_hash,
        key_prefix=f"sk-bxhttp-{tag}",
        user_id=user_id,
        account_id=user_id,
        quota_daily_cost_usd=Decimal("100.00"),
    )
    try:
        yield {"user_id": user_id, "key_hash": key_hash, "op_store": op_store}
    finally:
        await BatchStore(pool).delete_user_batches(user_id)
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM user_daily_cost WHERE user_id = $1", user_id)
            await conn.execute("DELETE FROM api_keys WHERE user_id = $1", user_id)
            await conn.execute("DELETE FROM users WHERE id = $1", user_id)


@pytest.fixture
def settings(monkeypatch, request) -> dict[str, str]:
    values = {
        # Left over from a version that held the newer kinds back: it controls
        # nothing now, so everything below runs with it off.
        "BATCH_EXPANSION_ENABLED": "0",
        "BATCH_WEBHOOK_ALLOW_PRIVATE_TARGETS": "1",
        "BATCH_SHARED_INTERACTIVE_LOAD": "0",
    }
    # Configure admission before gateway starts its workers: an already-running
    # scheduling round may otherwise still hold the previous config snapshot.
    values.update(getattr(request, "param", {}))
    monkeypatch.setattr(
        batch_config_module, "config_value", lambda key, default=None: values.get(key, default)
    )
    # The webhook secret is stored encrypted under API_KEY_SECRET: give this
    # test a synthetic one rather than relying on the ambient environment.
    synthetic = get_settings().model_copy(
        update={"api_key_secret": "batch-expansion-test-only-secret"}
    )
    monkeypatch.setattr(auth_module, "get_settings", lambda: synthetic)
    return values


async def _until(check, *, timeout: float = 20.0, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while True:
        value = await check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.05)
