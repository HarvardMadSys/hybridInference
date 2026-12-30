"""Project console API: ownership, budget validation and archiving."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.exceptions import AccountKeysSuspendedError, ProjectLimitReachedError
from serving.servers.deps import (
    get_current_user,
    get_embedding_adapters,
    get_model_visibility_resolver,
    get_operational_store,
    get_router,
)
from serving.servers.routers import projects
from serving.storage.pools import DatabaseBusyError

_ROW = {
    "id": "proj_eval",
    "name": "Eval",
    "description": None,
    "is_default": False,
    "budget_daily_usd": None,
    "budget_monthly_usd": None,
    "allowed_models": None,
    "max_concurrent_requests": None,
    "created_at": datetime(2026, 11, 1, tzinfo=UTC),
}


@pytest.fixture
def op_store():
    store = MagicMock()
    store.log_admin_action = AsyncMock()
    store.list_projects = AsyncMock(return_value=[dict(_ROW)])
    store.get_project = AsyncMock(return_value=dict(_ROW))
    store.get_default_project = AsyncMock(
        return_value=dict(_ROW, id="proj_default", name="Default")
    )
    store.create_project = AsyncMock(return_value=dict(_ROW))
    store.update_project = AsyncMock(return_value=dict(_ROW))
    store.archive_project = AsyncMock(return_value=2)
    store.get_project_spend = AsyncMock(return_value=(1.5, 10.0))
    store.get_account_budgets = AsyncMock(return_value=(100.0, 500.0))
    return store


@pytest.fixture
async def client(op_store):
    app = FastAPI()
    app.include_router(projects.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "user-1"}
    app.dependency_overrides[get_operational_store] = lambda: op_store
    app.dependency_overrides[get_router] = lambda: None
    app.dependency_overrides[get_embedding_adapters] = lambda: {}
    app.dependency_overrides[get_model_visibility_resolver] = lambda: None
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


@pytest.mark.asyncio
async def test_create_project_rejects_a_budget_above_the_account(client, op_store):
    response = await client.post(
        "/user/projects", json={"name": "Too big", "budget_daily_usd": 101}
    )

    assert response.status_code == 422
    op_store.create_project.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_concurrency_cap_past_the_limit_is_refused_before_the_database(client, op_store):
    """The column is a 4-byte integer: a larger number used to end in a 500."""
    body = {"name": "Eval", "max_concurrent_requests": 2_147_483_648}

    created = await client.post("/user/projects", json=body)
    updated = await client.patch("/user/projects/proj_eval", json=body)

    for response in (created, updated):
        assert response.status_code == 422
        assert [e["loc"] for e in response.json()["detail"]] == [
            ["body", "max_concurrent_requests"]
        ]
    op_store.create_project.assert_not_awaited()
    op_store.update_project.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_project_rejects_a_duplicate_name(client, op_store):
    op_store.list_projects.return_value = [dict(_ROW, name="Eval")]

    response = await client.post("/user/projects", json={"name": "eval"})

    assert response.status_code == 409
    op_store.create_project.assert_not_awaited()
    op_store.log_admin_action.assert_not_awaited()


def _refused_by(index: str) -> Exception:
    """What asyncpg raises for a write a unique index refuses, as far as the API reads it."""
    return Exception(f'duplicate key value violates unique constraint "{index}"')


@pytest.mark.asyncio
async def test_a_name_another_create_took_meanwhile_is_a_409(client, op_store):
    """The list read first misses a create that commits in between; the index does not."""
    op_store.list_projects.return_value = []
    op_store.create_project.side_effect = _refused_by("idx_projects_user_name")

    response = await client.post("/user/projects", json={"name": "Eval"})

    assert response.status_code == 409
    assert response.json()["detail"] == "A project with that name already exists."


@pytest.mark.asyncio
async def test_a_project_past_the_limit_is_a_409(client, op_store):
    op_store.create_project.side_effect = ProjectLimitReachedError(100)

    response = await client.post("/user/projects", json={"name": "One more"})

    assert response.status_code == 409
    assert response.json()["detail"] == "An account may hold at most 100 active projects."


@pytest.mark.asyncio
async def test_renaming_to_a_name_in_use_is_a_409(client, op_store):
    op_store.update_project.side_effect = _refused_by("idx_projects_user_name")

    response = await client.patch("/user/projects/proj_eval", json={"name": "Taken"})

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_another_unique_violation_is_not_a_name_conflict(client, op_store):
    op_store.update_project.side_effect = _refused_by("projects_pkey")

    with pytest.raises(Exception, match="projects_pkey"):
        await client.patch("/user/projects/proj_eval", json={"name": "Other"})


@pytest.mark.asyncio
async def test_create_project_returns_it(client, op_store):
    op_store.list_projects.return_value = []
    op_store.get_project_spend.side_effect = DatabaseBusyError("request pool busy")
    with patch.object(
        projects, "_canonical_allowlist", new_callable=AsyncMock, return_value=["m-1"]
    ):
        response = await client.post(
            "/user/projects",
            json={
                "name": "Eval",
                "description": "Evaluation jobs",
                "max_concurrent_requests": 2_147_483_647,
                "budget_daily_usd": 10,
                "allowed_models": ["m-1"],
            },
        )

    assert response.status_code == 201
    op_store.log_admin_action.assert_awaited_once()
    assert op_store.log_admin_action.await_args.kwargs["action"] == "create_project"
    assert response.json()["id"] == "proj_eval"
    assert response.json()["spent_today_usd"] == response.json()["spent_month_usd"] == 0
    op_store.get_project_spend.assert_not_awaited()
    kwargs = op_store.create_project.call_args.kwargs
    assert kwargs["user_id"] == "user-1"
    assert kwargs["name"] == "Eval"
    assert kwargs["description"] == "Evaluation jobs"
    assert kwargs["max_concurrent_requests"] == 2_147_483_647
    assert kwargs["allowed_models"] == ["m-1"]


@pytest.mark.asyncio
async def test_another_accounts_project_is_a_404(client, op_store):
    op_store.get_project.return_value = None

    response = await client.get("/user/projects/proj_someone_else")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_the_default_project_cannot_be_archived(client, op_store):
    op_store.get_project.return_value = dict(_ROW, is_default=True, id="proj_default")

    response = await client.post("/user/projects/proj_default/archive")

    assert response.status_code == 409
    op_store.archive_project.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_returns_the_revoked_key_count(client, op_store):
    response = await client.post("/user/projects/proj_eval/archive")

    assert response.status_code == 200
    assert response.json()["keys_revoked"] == 2
    op_store.archive_project.assert_awaited_once_with("user-1", "proj_eval")


@pytest.mark.asyncio
async def test_a_project_holding_a_suspended_key_is_not_archived(client, op_store):
    """Archiving would revoke the key, and with it the suspension of the account's keys."""
    op_store.archive_project.side_effect = AccountKeysSuspendedError()

    response = await client.post("/user/projects/proj_eval/archive")

    assert response.status_code == 409
    assert response.json()["detail"] == projects._SUSPENDED_KEY_HELD


@pytest.mark.asyncio
async def test_project_name_cannot_be_cleared(client, op_store):
    response = await client.patch("/user/projects/proj_eval", json={"name": None})

    assert response.status_code == 422
    op_store.update_project.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"name": "Renamed"},
        {"allowed_models": None},
        # The console's dialog sends every budget back, changed or not.
        {"name": "Renamed", "budget_daily_usd": 150, "budget_monthly_usd": 900},
        {"budget_daily_usd": 90, "budget_monthly_usd": 900},
        {"budget_daily_usd": None},
    ],
)
async def test_a_kept_budget_above_a_lowered_quota_does_not_block_a_change(
    client, op_store, change
):
    op_store.get_project.return_value = dict(
        _ROW, budget_daily_usd=Decimal("150.0000"), budget_monthly_usd=Decimal("900.0000")
    )

    response = await client.patch("/user/projects/proj_eval", json=change)

    assert response.status_code == 200, response.text
    op_store.update_project.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"budget_daily_usd": 149}, {"budget_monthly_usd": 901}])
async def test_a_changed_budget_above_the_quota_is_still_refused(client, op_store, change):
    op_store.get_project.return_value = dict(
        _ROW, budget_daily_usd=Decimal("150.0000"), budget_monthly_usd=Decimal("900.0000")
    )

    response = await client.patch("/user/projects/proj_eval", json=change)

    assert response.status_code == 422
    op_store.update_project.assert_not_awaited()
