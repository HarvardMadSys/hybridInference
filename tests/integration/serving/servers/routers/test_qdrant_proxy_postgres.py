"""The Qdrant proxy's bounds through the whole gateway, for an account's own API key.

The unit tests drive the router alone, with its authentication replaced. Here
``create_app()`` serves it behind every middleware it runs behind in a
deployment -- the request deadline, the body limit, request logging -- and a key
stored in PostgreSQL authenticates the caller, sent in the ``api-key`` header as
Roo Code and Kilo Code send it. :class:`~tests.fixtures.qdrant_upstream.FakeQdrant`
stands in for the shared Qdrant.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from serving.http import AsyncHTTPClient
from serving.servers.auth import generate_api_key, hash_api_key
from serving.servers.routers import qdrant_proxy
from tests.fixtures.auth_helpers import seed_test_user
from tests.fixtures.qdrant_upstream import IDE_COLLECTION, FakeQdrant

if TYPE_CHECKING:
    from httpx import AsyncClient

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest.fixture
async def account(require_db) -> tuple[str, dict[str, str]]:
    """An ordinary account, and its API key as a Qdrant client sends it."""
    user = await seed_test_user(require_db, email=f"qdrant_{uuid4().hex[:12]}@signuptest.dev")
    api_key = generate_api_key()
    await require_db.create_key(
        key_hash=hash_api_key(api_key),
        key_prefix=api_key[:12],
        user_id=user["id"],
        account_id=user["id"],
        quota_daily_cost_usd=Decimal("10.00"),
    )
    return user["id"], {"api-key": api_key}


@pytest.fixture
def qdrant(monkeypatch) -> FakeQdrant:
    """The shared Qdrant behind the gateway, as the proxy reaches it.

    Each test has an account of its own, so the collections the proxy has seen
    bounded in another test are never this test's.
    """
    fake = FakeQdrant()
    monkeypatch.setattr(AsyncHTTPClient, "shared", classmethod(lambda cls: fake))
    return fake


def _owned(qdrant: FakeQdrant, user_id: str) -> list[str]:
    return [n for n in qdrant.names() if qdrant_proxy._unscope_collection(n, user_id) is not None]


async def test_a_key_creates_only_collections_qdrant_bounds(
    auth_client: AsyncClient, account, qdrant: FakeQdrant
):
    user_id, headers = account
    assert (await auth_client.get("/v1/qdrant/collections")).status_code == 401

    # The largest vector Qdrant takes, 256 KiB a point: refused before Qdrant sees it.
    too_wide = await auth_client.put(
        "/v1/qdrant/collections/a",
        json={"vectors": {"size": 65536, "distance": "Dot", "on_disk": False}},
        headers=headers,
    )
    assert too_wide.status_code == 403
    assert qdrant.requests == []

    created = await auth_client.put(
        "/v1/qdrant/collections/ws", json=IDE_COLLECTION, headers=headers
    )
    assert created.status_code == 200, created.text
    scoped = qdrant_proxy._scope_collection("ws", user_id)
    held = qdrant.collections[scoped]["config"]
    assert held["strict_mode_config"] == qdrant_proxy.STRICT_MODE
    assert held["on_disk_payload"] is True

    # A write waits until Qdrant has applied it, whatever the client asked.
    points = {"points": [{"id": 1, "vector": [0.03125] * 1024, "payload": {"filePath": "a.ts"}}]}
    upsert = await auth_client.put(
        "/v1/qdrant/collections/ws/points?wait=false", json=points, headers=headers
    )
    assert upsert.status_code == 200, upsert.text
    [sent] = qdrant.requests_to("PUT", f"/collections/{scoped}/points")
    assert urlsplit(sent["url"]).query == "wait=true"
    assert json.loads(sent["data"]) == points


async def test_a_burst_of_creates_ends_at_the_accounts_share(
    auth_client: AsyncClient, account, qdrant: FakeQdrant
):
    user_id, headers = account
    limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
    burst = qdrant_proxy.MAX_INFLIGHT_PER_USER
    owned = [qdrant_proxy._scope_collection(f"ws-{i}", user_id) for i in range(limit - 1)]
    qdrant.listing = json.dumps({"result": {"collections": [{"name": n} for n in owned]}}).encode()
    # Qdrant takes a while to create a collection, so every create of the burst
    # would count the account's collections before the first exists.
    qdrant.create_delay = 0.1

    responses = await asyncio.gather(
        *(
            auth_client.put(
                f"/v1/qdrant/collections/burst-{i}", json=IDE_COLLECTION, headers=headers
            )
            for i in range(burst)
        )
    )

    assert sorted(r.status_code for r in responses) == [200] + [403] * (burst - 1)
    assert len(_owned(qdrant, user_id)) == limit
