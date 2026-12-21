"""Site update writes and their audit records."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers.admin import site_updates
from tests.fixtures.audit import ADMIN_ACTOR, AuditRowRecorder


def _client(pools, store) -> AsyncClient:
    app = FastAPI()
    app.include_router(site_updates.router)
    app.state.services = AppServices(router=MagicMock(), db_pools=pools, operational_store=store)
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_each_site_update_write_audits_the_same_announcement(mock_db_pools):
    audit = AuditRowRecorder()
    conn = mock_db_pools.pool.acquire.return_value.__aenter__.return_value
    now = datetime.now(UTC)

    async def save(_sql, update_id, title, body, placement, published, url, label, admin):
        return {
            "id": update_id,
            "title": title,
            "body": body,
            "placement": placement,
            "published": published,
            "link_url": url,
            "link_label": label,
            "created_by": admin,
            "created_at": now,
            "updated_at": now,
        }

    conn.fetchrow.side_effect = save
    async with _client(mock_db_pools, audit.store) as client:
        created = await client.post("/admin/site-updates", json={"title": "Notice"})
        assert created.status_code == 201
        update_id = created.json()["id"]
        path = f"/admin/site-updates/{update_id}"
        conn.fetchrow.side_effect = None
        conn.fetchrow.return_value = {**created.json(), "published": False}
        assert (await client.patch(path, json={"published": False})).status_code == 200
        assert (await client.delete(path)).status_code == 200

    assert [row["action"] for row in audit.rows] == [
        "site_update_create",
        "site_update_update",
        "site_update_delete",
    ]
    for row in audit.rows:
        assert row["actor_id"] == "admin-1"
        assert (row["target_type"], row["target_id"]) == ("site_update", update_id)


@pytest.mark.asyncio
async def test_missing_audit_store_prevents_an_unrecorded_write(mock_db_pools):
    async with _client(mock_db_pools, None) as client:
        response = await client.post("/admin/site-updates", json={"title": "Notice"})
    assert response.status_code == 503
    mock_db_pools.pool.acquire.assert_not_called()
