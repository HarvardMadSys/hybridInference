"""Admin endpoints for batch work: per-model caps, every user's batches, and live health."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.batch import config as batch_config_module
from serving.batch.model_limits import BatchModelLimits
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from serving.servers.routers.admin import batch as admin_batch

ADMIN = {"Authorization": "Bearer test-admin"}


class _FakeBatchStore:
    """The ``BatchStore`` methods the admin endpoints call, over dicts."""

    def __init__(self) -> None:
        self.limits: dict[str, int] = {}
        self.stats: dict[str, dict[str, int]] = {}
        self.writes: list[tuple] = []
        #: Raised after a write is applied: a commit whose reply was lost.
        self.write_error: Exception | None = None
        #: The stored size of each item's content, for the page's byte budget.
        self.item_bytes = 1
        #: What ``health`` answers.
        self.health_rows: dict = {
            "models": [],
            "interactive": {},
            "workers": [],
            "paused": [],
            "recent": [],
        }
        #: What ``item_diagnostics`` answers, whatever it is asked.
        self.diagnostics: list[dict] = []
        #: What ``list_batches`` answers, and the filters it was last asked with.
        self.batches: list[dict] = [
            {"id": "batch_a", "user_id": "u-named", "status": "completed"},
            {"id": "batch_b", "user_id": "u-gone", "status": "completed"},
        ]
        self.list_filters: dict | None = None
        #: The open requests of each batch, for ``batch_activity``; none by default.
        self.activity: dict[str, dict] = {}

    async def list_model_limits(self) -> dict[str, int]:
        return dict(self.limits)

    async def set_model_limit(
        self, model_id: str, max_concurrency: int, updated_by: str | None
    ) -> None:
        self.writes.append(("set", model_id, max_concurrency, updated_by))
        self.limits[model_id] = max_concurrency
        if self.write_error is not None:
            raise self.write_error

    async def delete_model_limit(self, model_id: str) -> bool:
        self.writes.append(("delete", model_id))
        existed = self.limits.pop(model_id, None) is not None
        if self.write_error is not None:
            raise self.write_error
        return existed

    async def model_stats(self) -> dict[str, dict[str, int]]:
        return {model_id: dict(counts) for model_id, counts in self.stats.items()}

    async def cancel_batch(self, batch_id: str) -> dict | None:
        self.writes.append(("cancel", batch_id))
        return {"id": batch_id, "user_id": "u-owner"} if batch_id == "batch_1" else None

    async def list_batches(self, **filters) -> list[dict]:
        self.list_filters = filters
        return [dict(row) for row in self.batches]

    async def batch_activity(self, batch_ids: list[str]) -> dict[str, dict]:
        # Like the store: no read for no batch, and a row for every one asked.
        if not batch_ids:
            return {}
        self.writes.append(("activity", tuple(batch_ids)))
        none_open = {
            "running": 0,
            "stalled": 0,
            "queued": 0,
            "deferred": 0,
            "next_attempt_at": None,
            "models": {},
        }
        return {batch_id: dict(self.activity.get(batch_id, none_open)) for batch_id in batch_ids}

    async def get_batch(self, batch_id: str) -> dict | None:
        return {"id": batch_id, "user_id": "u-owner"} if batch_id == "batch_1" else None

    async def item_contents(
        self, batch_id: str, *, after: int, limit: int, max_bytes: int
    ) -> tuple[list[dict], bool]:
        self.writes.append(("contents", batch_id, after, limit, max_bytes))
        items = [
            {
                "id": n,
                "custom_id": f"req-{n}",
                "request": {"messages": [{"role": "user", "content": f"q{n}"}]},
                "completed_at": None,
            }
            for n in (1, 2, 3)
        ]
        after_cursor = [item for item in items if item["id"] > after]
        # Like the store: one item at least, then as many as fit the budget.
        page = after_cursor[: max(1, min(limit, max_bytes // self.item_bytes))]
        return page, len(page) < len(after_cursor)

    async def health(
        self, *, recent_seconds: float, seen_seconds: float, load_ttl_seconds: float
    ) -> dict:
        self.writes.append(("health", recent_seconds, seen_seconds, load_ttl_seconds))
        return {
            key: [dict(row) for row in value] if isinstance(value, list) else dict(value)
            for key, value in self.health_rows.items()
        }

    async def item_diagnostics(
        self, batch_id: str, *, status: str | None, after: int, limit: int
    ) -> tuple[list[dict], bool]:
        self.writes.append(("diagnostics", batch_id, status, after, limit))
        return [dict(row) for row in self.diagnostics], False

    async def item_breakdown(self, batch_id: str) -> dict:
        self.writes.append(("breakdown", batch_id))
        return {
            "items": [{"status": "failed", "code": "timeout", "items": 1, "attempts": 2}],
            "attempts": [{"outcome": "retry", "code": "timeout", "attempts": 1}],
        }

    async def user_labels(self, user_ids: list[str]) -> dict[str, dict]:
        self.writes.append(("labels", tuple(user_ids)))
        return {"u-named": {"user_name": "Ada", "email": "ada@example.test"}}

    async def batch_summary(self) -> list[dict]:
        usage = {
            "batches": 1,
            "active": 0,
            "requests": 2,
            "completed": 2,
            "failed": 0,
            "cancelled": 0,
            "expired": 0,
            "cost_usd": 0.5,
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "unknown_cost_attempts": 0,
            "cached_tokens": 30,
            "cache_unrecorded_batches": 0,
            "last_created_at": None,
            "email": None,
        }
        return [
            {**usage, "user_id": "u-1", "user_name": "Ada"},
            {**usage, "user_id": "u-2", "user_name": None, "cache_unrecorded_batches": 1},
        ]


def _make_adapter(model_id: str):
    adapter = MagicMock()
    adapter.config.id = model_id
    adapter.config.name = model_id
    adapter.config.provider = "test"
    return adapter


def _by_id(body: dict) -> dict[str, dict]:
    return {model["model_id"]: model for model in body["models"]}


@pytest.fixture
def stored_settings(monkeypatch) -> dict[str, str]:
    """Database-backed settings as ``serving.batch.config`` reads them."""
    values: dict[str, str] = {}
    monkeypatch.setattr(
        batch_config_module, "config_value", lambda key, default=None: values.get(key, default)
    )
    return values


@pytest.fixture
async def admin_client(monkeypatch, stored_settings):
    store = _FakeBatchStore()
    router = FixedRouter()
    router.register_route(
        "public-model",
        [(_make_adapter("public-model"), 1.0)],
        aliases=["public-model-alias"],
    )
    router.register_route("provider/model", [(_make_adapter("provider/model"), 1.0)])
    router.register_route("staged-model", [(_make_adapter("staged-model"), 1.0)], published=False)

    app = FastAPI()
    app.state.services = AppServices(
        router=router,
        embedding_adapters={"bge-m3": _make_adapter("bge-m3")},
        operational_store=MagicMock(),
        batch_store=store,
        batch_model_limits=BatchModelLimits(store, ttl=3600.0),
    )
    app.include_router(admin_router.router)
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    audit = AsyncMock()
    monkeypatch.setattr("serving.servers.routers.admin.batch.log_admin_action", audit)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        client.app = app  # type: ignore[attr-defined]
        client.audit = audit  # type: ignore[attr-defined]
        yield client, store


# --- listing -------------------------------------------------------------------


async def test_list_shows_every_canonical_chat_model_at_the_default(admin_client):
    client, _ = admin_client

    response = await client.get("/admin/batch/models", headers=ADMIN)

    assert response.status_code == 200
    body = response.json()
    assert body["default_concurrency"] == 64
    # Aliases, unpublished routes and embedding models are not listed.
    assert [model["model_id"] for model in body["models"]] == ["provider/model", "public-model"]
    assert _by_id(body)["public-model"] == {
        "model_id": "public-model",
        "max_concurrency": None,
        "effective_concurrency": 64,
        "running": 0,
        "queued": 0,
    }


async def test_list_reports_overrides_load_and_models_only_the_store_knows(admin_client):
    client, store = admin_client
    store.limits = {"public-model": 0, "retired-model": 2}
    store.stats = {
        "public-model": {"running": 0, "queued": 5},
        "provider/model": {"running": 3, "queued": 7},
        "gone-model": {"running": 1, "queued": 0},
    }

    response = await client.get("/admin/batch/models", headers=ADMIN)

    assert response.status_code == 200
    models = _by_id(response.json())
    assert list(models) == ["gone-model", "provider/model", "public-model", "retired-model"]
    # A cap of 0 pauses the model while its requests wait.
    assert models["public-model"]["max_concurrency"] == 0
    assert models["public-model"]["effective_concurrency"] == 0
    assert models["public-model"]["queued"] == 5
    assert models["provider/model"]["max_concurrency"] is None
    assert models["provider/model"]["effective_concurrency"] == 64
    assert models["provider/model"]["running"] == 3
    # A cap left behind by a model that is no longer routed, and a model that
    # still has batch requests open, stay visible.
    assert models["retired-model"]["effective_concurrency"] == 2
    assert models["gone-model"]["running"] == 1
    assert models["gone-model"]["max_concurrency"] is None


async def test_list_reads_the_default_cap_live(admin_client, stored_settings):
    client, _ = admin_client
    stored_settings["BATCH_MODEL_CONCURRENCY"] = "9"

    response = await client.get("/admin/batch/models", headers=ADMIN)

    body = response.json()
    assert body["default_concurrency"] == 9
    assert _by_id(body)["public-model"]["effective_concurrency"] == 9


# --- setting and clearing ------------------------------------------------------------


async def test_patch_sets_a_cap(admin_client):
    client, store = admin_client
    store.stats = {"public-model": {"running": 1, "queued": 2}}

    response = await client.patch(
        "/admin/batch/models/public-model", json={"max_concurrency": 2}, headers=ADMIN
    )

    assert response.status_code == 200
    assert response.json() == {
        "model_id": "public-model",
        "max_concurrency": 2,
        "effective_concurrency": 2,
        "running": 1,
        "queued": 2,
    }
    assert store.writes == [("set", "public-model", 2, "admin-token")]
    assert store.limits == {"public-model": 2}


@pytest.mark.parametrize("cap", [0, 10_000])
async def test_patch_accepts_every_cap_in_range(admin_client, cap):
    client, store = admin_client

    response = await client.patch(
        "/admin/batch/models/public-model", json={"max_concurrency": cap}, headers=ADMIN
    )

    assert response.status_code == 200
    assert response.json()["effective_concurrency"] == cap
    assert store.limits == {"public-model": cap}


@pytest.mark.parametrize(
    "path",
    [
        "/admin/batch/models/provider/model",
        # The console encodes the id as one path segment.
        "/admin/batch/models/provider%2Fmodel",
    ],
)
async def test_patch_supports_slash_model_ids(admin_client, path):
    client, store = admin_client

    response = await client.patch(path, json={"max_concurrency": 1}, headers=ADMIN)

    assert response.status_code == 200
    assert response.json()["model_id"] == "provider/model"
    assert store.limits == {"provider/model": 1}


async def test_patch_null_clears_the_cap(admin_client, stored_settings):
    client, store = admin_client
    store.limits = {"public-model": 3}
    stored_settings["BATCH_MODEL_CONCURRENCY"] = "6"

    response = await client.patch(
        "/admin/batch/models/public-model", json={"max_concurrency": None}, headers=ADMIN
    )

    assert response.status_code == 200
    assert response.json()["max_concurrency"] is None
    assert response.json()["effective_concurrency"] == 6
    assert store.writes == [("delete", "public-model")]
    assert store.limits == {}


async def test_patch_clears_the_cap_of_a_model_no_longer_routed(admin_client):
    client, store = admin_client
    store.limits = {"retired-model": 2}

    response = await client.patch(
        "/admin/batch/models/retired-model", json={"max_concurrency": None}, headers=ADMIN
    )

    assert response.status_code == 200
    assert store.limits == {}


@pytest.mark.parametrize(
    "model_id",
    ["does-not-exist", "public-model-alias", "staged-model", "bge-m3", "retired-model"],
)
async def test_patch_setting_a_cap_needs_a_routed_canonical_chat_model(admin_client, model_id):
    client, store = admin_client
    store.limits = {"retired-model": 2}

    response = await client.patch(
        f"/admin/batch/models/{model_id}", json={"max_concurrency": 1}, headers=ADMIN
    )

    assert response.status_code == 404
    assert store.writes == []
    client.audit.assert_not_awaited()


async def test_patch_clearing_an_unknown_model_without_a_cap_is_404(admin_client):
    client, store = admin_client

    response = await client.patch(
        "/admin/batch/models/does-not-exist", json={"max_concurrency": None}, headers=ADMIN
    )

    assert response.status_code == 404
    assert store.writes == []


@pytest.mark.parametrize(
    "body",
    [
        {"max_concurrency": -1},
        {"max_concurrency": 10_001},
        {"max_concurrency": True},
        {"max_concurrency": "4"},
        {"max_concurrency": 2.5},
        {},
    ],
)
async def test_patch_refuses_a_value_that_is_not_a_cap(admin_client, body):
    client, store = admin_client

    response = await client.patch("/admin/batch/models/public-model", json=body, headers=ADMIN)

    assert response.status_code == 422
    assert store.writes == []


# --- what a write leaves behind --------------------------------------------------------


async def test_patch_applies_to_the_cached_caps_at_once(admin_client):
    client, _ = admin_client
    limits = client.app.state.services.batch_model_limits
    assert await limits.limit_for("public-model", 4) == 4

    response = await client.patch(
        "/admin/batch/models/public-model", json={"max_concurrency": 0}, headers=ADMIN
    )

    assert response.status_code == 200
    assert await limits.limit_for("public-model", 4) == 0


async def test_an_ambiguous_write_still_fences_the_cached_caps(admin_client):
    client, store = admin_client
    limits = client.app.state.services.batch_model_limits
    assert await limits.limit_for("public-model", 4) == 4
    store.write_error = RuntimeError("connection dropped after commit")

    with pytest.raises(RuntimeError, match="connection dropped after commit"):
        await client.patch(
            "/admin/batch/models/public-model", json={"max_concurrency": 0}, headers=ADMIN
        )

    assert await limits.limit_for("public-model", 4) == 0


async def test_patch_writes_an_audit_record(admin_client):
    client, store = admin_client
    store.limits = {"public-model": 3}

    await client.patch(
        "/admin/batch/models/public-model", json={"max_concurrency": 1}, headers=ADMIN
    )

    client.audit.assert_awaited_once()
    args = client.audit.await_args.args
    assert args[0] is client.app.state.services.operational_store
    kwargs = client.audit.await_args.kwargs
    assert kwargs["action"] == "batch.models.update"
    assert kwargs["actor"].type == "admin_token"
    assert kwargs["actor"].id is None
    assert kwargs["target"].type == "model"
    assert kwargs["target"].id == "public-model"
    assert kwargs["details"] == {
        "model_id": "public-model",
        "old_max_concurrency": 3,
        "new_max_concurrency": 1,
    }


async def test_cancelling_a_users_batch_audits_it_against_its_owner(admin_client, monkeypatch):
    client, store = admin_client
    monkeypatch.setattr(
        "serving.servers.routers.batch_console.batch_view", lambda row: {"id": row["id"]}
    )

    response = await client.post("/admin/batch/jobs/batch_1/cancel", headers=ADMIN)

    assert response.status_code == 200
    assert store.writes == [("cancel", "batch_1")]
    client.audit.assert_awaited_once()
    kwargs = client.audit.await_args.kwargs
    assert kwargs["action"] == "batch.jobs.cancel"
    assert kwargs["actor"].type == "admin_token"
    assert (kwargs["target"].type, kwargs["target"].id) == ("user", "u-owner")
    assert kwargs["details"] == {"batch_id": "batch_1"}


async def test_the_batch_list_names_each_owner(admin_client, monkeypatch):
    client, store = admin_client
    monkeypatch.setattr(
        "serving.servers.routers.batch_console.batch_view",
        lambda row: {"id": row["id"], "user_id": row["user_id"], "status": "completed"},
    )

    response = await client.get("/admin/batch/jobs", headers=ADMIN)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data == [
        {
            "id": "batch_a",
            "user_id": "u-named",
            "status": "completed",
            "user_name": "Ada",
            "user_email": "ada@example.test",
            "activity": None,
        },
        # An owner with no account (or no name) still lists, by id.
        {
            "id": "batch_b",
            "user_id": "u-gone",
            "status": "completed",
            "user_name": None,
            "user_email": None,
            "activity": None,
        },
    ]
    # One lookup for the page, not one per batch; finished batches need no
    # count of their open requests.
    assert store.writes == [("labels", ("u-named", "u-gone"))]


async def test_the_batch_list_says_how_each_open_batchs_requests_stand(admin_client):
    client, store = admin_client
    store.batches = [
        {"id": "batch_open", "user_id": "u-named", "status": "in_progress"},
        # Expired while requests still run: it shows in progress until they end.
        {
            "id": "batch_draining",
            "user_id": "u-named",
            "status": "expired",
            "phase": "runnable",
            "schema_version": 2,
        },
        {"id": "batch_done", "user_id": "u-named", "status": "completed"},
    ]
    by_model = {
        "model-a": {"queued": 4, "deferred": 1},
        # Only running on this model: no request of it waits.
        "model-b": {"queued": 0, "deferred": 0},
        "model-c": {"queued": 1, "deferred": 0},
    }
    store.activity = {
        "batch_open": {
            "running": 2,
            "stalled": 1,
            "queued": 5,
            "deferred": 1,
            "next_attempt_at": _T,
            "models": by_model,
        }
    }

    response = await client.get("/admin/batch/jobs", headers=ADMIN)

    assert response.status_code == 200
    data = {batch["id"]: batch for batch in response.json()["data"]}
    # The totals, and each model's waiting requests as the store counts them.
    assert data["batch_open"]["activity"] == {
        "running": 2,
        "stalled": 1,
        "queued": 5,
        "deferred": 1,
        "next_attempt_at": int(_T.timestamp()),
        "models": by_model,
    }
    # Open with no open request left: zeros and no model, not None.
    assert data["batch_draining"]["status"] == "in_progress"
    assert data["batch_draining"]["activity"] == {
        "running": 0,
        "stalled": 0,
        "queued": 0,
        "deferred": 0,
        "next_attempt_at": None,
        "models": {},
    }
    assert data["batch_done"]["activity"] is None
    # One read for the page's open batches, and only them.
    assert ("activity", ("batch_open", "batch_draining")) in store.writes
    assert sum(write[0] == "activity" for write in store.writes) == 1


async def test_the_batch_list_filters_by_group_and_pages_up_to_500(admin_client):
    client, store = admin_client

    response = await client.get(
        "/admin/batch/jobs?category=processing&limit=500&user_id=u-named", headers=ADMIN
    )

    assert response.status_code == 200
    assert store.list_filters == {
        "user_id": "u-named",
        "limit": 501,
        "after": None,
        "status": None,
        "category": "processing",
    }
    default = await client.get("/admin/batch/jobs", headers=ADMIN)
    assert default.status_code == 200
    assert (store.list_filters["category"], store.list_filters["limit"]) == (None, 51)
    # Every finished batch, whatever its group: the store's own filter.
    finished = await client.get("/admin/batch/jobs?category=finished", headers=ADMIN)
    assert finished.status_code == 200
    assert store.list_filters["category"] == "finished"


@pytest.mark.parametrize("query", ["category=open", "category=", "limit=501", "limit=0"])
async def test_the_batch_list_refuses_an_unknown_group_or_page_size(admin_client, query):
    client, store = admin_client
    store.list_filters = None

    response = await client.get(f"/admin/batch/jobs?{query}", headers=ADMIN)

    assert response.status_code == 422
    assert store.list_filters is None


async def test_the_summary_totals_cached_input_and_names_each_owner(admin_client):
    client, _ = admin_client

    response = await client.get("/admin/batch/summary", headers=ADMIN)

    assert response.status_code == 200
    body = response.json()
    assert [user["user_name"] for user in body["users"]] == ["Ada", None]
    assert body["totals"]["cached_tokens"] == 60
    assert body["totals"]["cache_unrecorded_batches"] == 1
    assert body["totals"]["prompt_tokens"] == 200


def _store_prompts(client, enabled: bool) -> None:
    client.app.state.services.log_store = MagicMock(store_full_prompts=enabled)


async def test_an_admin_reads_a_batchs_prompts_page_by_page(admin_client):
    client, _ = admin_client
    _store_prompts(client, True)

    first = await client.get("/admin/batch/jobs/batch_1/requests?limit=2", headers=ADMIN)
    assert first.status_code == 200
    body = first.json()
    assert [item["custom_id"] for item in body["data"]] == ["req-1", "req-2"]
    assert body["data"][0]["request"]["messages"][0]["content"] == "q1"
    assert (body["has_more"], body["last_id"]) == (True, 2)

    second = await client.get("/admin/batch/jobs/batch_1/requests?limit=2&after=2", headers=ADMIN)
    assert [item["custom_id"] for item in second.json()["data"]] == ["req-3"]
    assert second.json()["has_more"] is False

    # Each page that returned content is audited, against the batch's owner,
    # with the items it returned.
    assert client.audit.await_count == 2
    reads = [call.kwargs for call in client.audit.await_args_list]
    assert {kwargs["action"] for kwargs in reads} == {"batch.requests.read"}
    assert {(kwargs["target"].type, kwargs["target"].id) for kwargs in reads} == {
        ("user", "u-owner")
    }
    assert [kwargs["details"] for kwargs in reads] == [
        {"batch_id": "batch_1", "after": 0, "first_item_id": 1, "last_item_id": 2, "items": 2},
        {"batch_id": "batch_1", "after": 2, "first_item_id": 3, "last_item_id": 3, "items": 1},
    ]


async def test_a_page_of_prompts_is_bounded_by_size_as_well_as_count(admin_client):
    client, store = admin_client
    _store_prompts(client, True)
    store.item_bytes = admin_batch.CONTENTS_PAGE_BYTES // 2

    first = await client.get("/admin/batch/jobs/batch_1/requests?limit=3", headers=ADMIN)

    body = first.json()
    assert [item["custom_id"] for item in body["data"]] == ["req-1", "req-2"]
    assert (body["has_more"], body["last_id"]) == (True, 2)
    assert store.writes[-1] == ("contents", "batch_1", 0, 3, admin_batch.CONTENTS_PAGE_BYTES)
    second = await client.get("/admin/batch/jobs/batch_1/requests?limit=3&after=2", headers=ADMIN)
    assert [item["custom_id"] for item in second.json()["data"]] == ["req-3"]
    assert second.json()["has_more"] is False


async def test_a_page_past_the_last_item_returns_nothing_and_is_not_audited(admin_client):
    client, _ = admin_client
    _store_prompts(client, True)

    response = await client.get("/admin/batch/jobs/batch_1/requests?after=3", headers=ADMIN)

    assert response.status_code == 200
    assert response.json()["data"] == []
    client.audit.assert_not_awaited()


async def test_a_page_whose_read_cannot_be_audited_is_not_returned(admin_client):
    client, _ = admin_client
    _store_prompts(client, True)
    client.audit.side_effect = RuntimeError("audit log unavailable")

    with pytest.raises(RuntimeError):
        await client.get("/admin/batch/jobs/batch_1/requests?after=1", headers=ADMIN)


async def test_prompts_stay_unreadable_where_the_gateway_does_not_keep_them(admin_client):
    client, store = admin_client
    _store_prompts(client, False)

    response = await client.get("/admin/batch/jobs/batch_1/requests", headers=ADMIN)

    assert response.status_code == 403
    assert "db_store_full_content" in response.json()["detail"]
    assert not any(write[0] == "contents" for write in store.writes)
    client.audit.assert_not_awaited()


async def test_reading_an_unknown_batchs_prompts_is_a_404(admin_client):
    client, _ = admin_client
    _store_prompts(client, True)

    response = await client.get("/admin/batch/jobs/batch_missing/requests", headers=ADMIN)

    assert response.status_code == 404
    client.audit.assert_not_awaited()


async def test_reading_prompts_needs_an_administrator(admin_client):
    client, _ = admin_client
    _store_prompts(client, True)

    response = await client.get("/admin/batch/jobs/batch_1/requests")

    assert response.status_code == 401


async def test_cancelling_an_unknown_batch_is_a_404_and_not_audited(admin_client):
    client, _ = admin_client

    response = await client.post("/admin/batch/jobs/batch_missing/cancel", headers=ADMIN)

    assert response.status_code == 404
    client.audit.assert_not_awaited()


# --- access ----------------------------------------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-the-admin-token"}])
async def test_both_endpoints_need_an_administrator(admin_client, headers):
    client, store = admin_client

    listed = await client.get("/admin/batch/models", headers=headers)
    patched = await client.patch(
        "/admin/batch/models/public-model", json={"max_concurrency": 0}, headers=headers
    )

    assert listed.status_code == 401
    assert patched.status_code == 401
    assert store.writes == []


async def test_without_a_database_both_endpoints_say_so(admin_client):
    client, _ = admin_client
    client.app.state.services.batch_store = None

    listed = await client.get("/admin/batch/models", headers=ADMIN)
    patched = await client.patch(
        "/admin/batch/models/public-model", json={"max_concurrency": 0}, headers=ADMIN
    )

    assert listed.status_code == 500
    assert listed.json()["detail"] == "Database not configured"
    assert patched.status_code == 500


# --- live health -------------------------------------------------------------------------

_T = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _health_model(model_id: str, **counts) -> dict:
    row = {
        "model_id": model_id,
        "running": 0,
        "stalled": 0,
        "ready": 0,
        "backing_off": 0,
        "paused": 0,
        "held": 0,
        "retrying": 0,
        "ready_owners": 0,
        "oldest_ready_at": None,
        "next_retry_at": None,
    }
    row.update(counts)
    return row


async def test_health_sizes_each_models_room_as_a_worker_claims(admin_client, stored_settings):
    client, store = admin_client
    stored_settings["BATCH_INTERACTIVE_RESERVE"] = "2"
    store.limits = {"provider/model": 4}
    store.health_rows = {
        # An alias's batch work yields to the traffic of the model it names.
        "models": [
            _health_model(
                "public-model-alias",
                running=2,
                stalled=1,
                ready=3,
                ready_owners=2,
                oldest_ready_at=_T,
                next_retry_at=_T,
            ),
            _health_model("provider/model", running=4, ready=1),
        ],
        "interactive": {"public-model": 5, "provider/model": 1},
        "workers": [
            {
                "worker_id": "host:1:abc",
                "running": 2,
                "stalled": 1,
                "lease_expires_at": _T,
                "seen_at": None,
            }
        ],
        "paused": [{"reason": "quota", "batches": 1, "users": 1, "until": _T}],
        "recent": [{"outcome": "retry", "code": "timeout", "attempts": 3}],
    }

    response = await client.get("/admin/batch/health", headers=ADMIN)

    assert response.status_code == 200
    body = response.json()
    # Interactive load is read with the workers' own TTL; workers are listed longer.
    assert ("health", 3600, 30.0, 10.0) in store.writes
    models = _by_id(body)
    alias = models["public-model-alias"]
    assert alias["interactive"] == 5
    assert alias["max_concurrency"] is None
    assert alias["effective_concurrency"] == 64
    # The cap, less interactive load and its reserve, less the live leases; a
    # stalled request takes no room, as the next claim takes it back.
    assert alias["room"] == 64 - 5 - 2 - 2
    assert alias["oldest_ready_at"] == int(_T.timestamp())
    assert alias["next_retry_at"] == int(_T.timestamp())
    capped = models["provider/model"]
    assert (capped["max_concurrency"], capped["effective_concurrency"]) == (4, 4)
    assert capped["room"] == 0
    # Neither model has a lab route.
    assert (alias["lab_paused"], capped["lab_paused"]) == (False, False)
    assert (alias["lab_routes"], capped["lab_routes"]) == (False, False)
    assert body["workers"][0]["lease_expires_at"] == int(_T.timestamp())
    assert body["workers"][0]["seen_at"] is None
    assert body["paused"] == [
        {"reason": "quota", "batches": 1, "users": 1, "until": int(_T.timestamp())}
    ]
    assert body["recent"] == [{"outcome": "retry", "code": "timeout", "attempts": 3}]
    assert body["interactive_reserve"] == 2
    assert body["role_concurrency"]["free"] == 8
    assert "interactive" not in body
    # No worker runs in this test's process.
    assert body["this_worker"] is None


async def test_health_room_ignores_interactive_load_when_batch_work_does_not_yield(
    admin_client, stored_settings
):
    client, store = admin_client
    stored_settings["BATCH_YIELD_TO_INTERACTIVE"] = "0"
    store.health_rows["models"] = [_health_model("public-model", running=10)]
    store.health_rows["interactive"] = {"public-model": 50}

    body = (await client.get("/admin/batch/health", headers=ADMIN)).json()

    assert body["yield_to_interactive"] is False
    assert _by_id(body)["public-model"]["room"] == 54


async def test_health_says_which_models_wait_for_a_lab_machine(admin_client, monkeypatch):
    client, store = admin_client
    store.health_rows["models"] = [
        _health_model("public-model-alias", ready=3),
        _health_model("provider/model", ready=1),
        _health_model("gone-model", ready=1),
    ]
    asked: list[str] = []

    def paused(_services, model_id: str) -> bool:
        asked.append(model_id)
        if model_id == "gone-model":
            raise RuntimeError("route table mid-reload")
        return model_id == "public-model"

    monkeypatch.setattr(admin_batch, "batch_route_paused", paused)

    response = await client.get("/admin/batch/health", headers=ADMIN)

    assert response.status_code == 200
    models = _by_id(response.json())
    # Asked under the canonical id: an alias shares its model's routes.
    assert models["public-model-alias"]["lab_paused"] is True
    assert models["provider/model"]["lab_paused"] is False
    # A model the check fails for is reported as not waiting; the view still answers.
    assert models["gone-model"]["lab_paused"] is False
    assert asked == ["public-model", "provider/model", "gone-model"]


_LAB_ROUTE_ID = "lab-model:lab-1"


def _with_lab_route(client, *, machine_on: bool = True, choice: bool | None = None):
    """Give ``lab-model`` (alias ``lab-alias``) an ordinary route and one on ``lab-1``.

    A GPU wait of such a model may be either. *machine_on* is ``lab-1``'s switch,
    *choice* the lab route's stored batch choice (None: its default, allowed).
    """
    from serving.config.batch_routes import BatchRouteResolver
    from serving.config.lab_machines import LabMachine, LabMachineResolver, LabMachinesDocument

    lab = _make_adapter("lab-model")
    lab.config.route_metadata = {"lab_machine": "lab-1", "route_id": _LAB_ROUTE_ID}
    router = client.app.state.services.router
    router.register_route(
        "lab-model", [(_make_adapter("lab-model"), 1.0), (lab, 1.0)], aliases=["lab-alias"]
    )
    switches = LabMachineResolver(store=None)
    switches.set_document(
        LabMachinesDocument(enabled=True, machines={"lab-1": LabMachine(enabled=machine_on)})
    )
    resolver = BatchRouteResolver(store=None, lab_machines=switches)
    if choice is not None:
        resolver.set_choice("lab-model", _LAB_ROUTE_ID, choice)
    router.batch_route_resolver = resolver
    return router


async def test_health_says_which_models_have_lab_routes(admin_client, monkeypatch):
    client, store = admin_client
    # Switched off for batch work: still a lab route its batch work may use.
    _with_lab_route(client, machine_on=False)
    store.health_rows["models"] = [
        _health_model("lab-alias", ready=3),
        _health_model("public-model", ready=1),
        _health_model("gone-model", ready=1),
    ]
    monkeypatch.setattr(admin_batch, "batch_route_paused", lambda _services, _model_id: False)
    real = admin_batch.batch_may_use_lab_route
    asked: list[str] = []

    def may_use(services, model_id: str) -> bool:
        asked.append(model_id)
        if model_id == "gone-model":
            raise RuntimeError("route table mid-reload")
        return real(services, model_id)

    monkeypatch.setattr(admin_batch, "batch_may_use_lab_route", may_use)

    response = await client.get("/admin/batch/health", headers=ADMIN)

    assert response.status_code == 200
    models = _by_id(response.json())
    # Asked under the canonical id: an alias shares its model's routes.
    assert models["lab-alias"]["lab_routes"] is True
    assert models["public-model"]["lab_routes"] is False
    # A model the check fails for is reported without one; the view still answers.
    assert models["gone-model"]["lab_routes"] is False
    assert asked == ["lab-model", "public-model", "gone-model"]
    # Having a lab route is not waiting for one.
    assert models["lab-alias"]["lab_paused"] is False


class _OtherRouterRegistry:
    """A model router registry that routes every model with another strategy."""

    def get_router_name(self, model_id: str) -> str:
        return "routewise"

    def get_router(self, model_id: str) -> object:
        return object()


@pytest.mark.parametrize(
    "unusable",
    ["another strategy", "refused by its choice", "no switches"],
)
async def test_health_leaves_out_lab_routes_batch_work_never_uses(admin_client, unusable):
    """A GPU wait of such a model is never its lab machine's batch engine."""
    client, store = admin_client
    router = _with_lab_route(client, choice=False if unusable == "refused by its choice" else None)
    if unusable == "another strategy":
        client.app.state.services.model_router_registry = _OtherRouterRegistry()
    elif unusable == "no switches":
        router.batch_route_resolver = None
    store.health_rows["models"] = [_health_model("lab-model", ready=3)]

    response = await client.get("/admin/batch/health", headers=ADMIN)

    assert response.status_code == 200
    row = _by_id(response.json())["lab-model"]
    assert row["lab_routes"] is False
    assert row["lab_paused"] is False


async def test_health_carries_what_only_this_processs_worker_knows(admin_client):
    client, _ = admin_client
    scheduler = MagicMock()
    scheduler.status_snapshot.return_value = {"worker_id": "host:1:abc", "running": True}
    client.app.state.services.batch_scheduler = scheduler

    body = (await client.get("/admin/batch/health", headers=ADMIN)).json()

    assert body["this_worker"] == {"worker_id": "host:1:abc", "running": True}


# --- a batch's requests, without content ---------------------------------------------------


async def test_an_admin_reads_where_a_batchs_requests_stand_without_their_content(admin_client):
    client, store = admin_client
    # No prompt is kept: what the worker did with each request is still readable.
    _store_prompts(client, False)
    store.diagnostics = [
        {
            "id": 7,
            "custom_id": "slow",
            "model_id": "public-model",
            "status": "queued",
            "attempts": 2,
            "next_attempt_at": _T,
            "claimed_by": None,
            "lease_expires_at": None,
            "started_at": _T,
            "completed_at": None,
            "status_code": 504,
            "error": {"code": "timeout", "message": "upstream timed out", "status": 504},
            "prompt_tokens": None,
            "completion_tokens": None,
            "cost_usd": None,
            "cost_status": "unknown",
            "request_id": "req_1",
        }
    ]

    response = await client.get(
        "/admin/batch/jobs/batch_1/items?status=queued&limit=20", headers=ADMIN
    )

    assert response.status_code == 200
    body = response.json()
    assert ("diagnostics", "batch_1", "queued", 0, 20) in store.writes
    [item] = body["data"]
    assert item["next_attempt_at"] == int(_T.timestamp())
    assert item["started_at"] == int(_T.timestamp())
    assert item["completed_at"] is None
    assert item["error"]["code"] == "timeout"
    assert "request" not in item and "response" not in item
    assert body["breakdown"]["items"] == [
        {"status": "failed", "code": "timeout", "items": 1, "attempts": 2}
    ]
    assert (body["has_more"], body["last_id"]) == (False, 7)
    assert isinstance(body["generated_at"], int)
    # Content-free, so not an audited read.
    client.audit.assert_not_awaited()


async def test_a_later_page_of_request_states_carries_no_breakdown(admin_client):
    client, store = admin_client

    body = (await client.get("/admin/batch/jobs/batch_1/items?after=7", headers=ADMIN)).json()

    assert body["breakdown"] is None
    assert body["last_id"] is None
    assert not any(write[0] == "breakdown" for write in store.writes)


async def test_request_states_of_an_unknown_batch_are_a_404(admin_client):
    client, store = admin_client

    response = await client.get("/admin/batch/jobs/batch_missing/items", headers=ADMIN)

    assert response.status_code == 404
    assert not any(write[0] == "diagnostics" for write in store.writes)


@pytest.mark.parametrize("query", ["status=bogus", "limit=0", "limit=201", "after=-1"])
async def test_request_states_refuse_a_query_out_of_range(admin_client, query):
    client, _ = admin_client

    response = await client.get(f"/admin/batch/jobs/batch_1/items?{query}", headers=ADMIN)

    assert response.status_code == 422


@pytest.mark.parametrize("path", ["/admin/batch/health", "/admin/batch/jobs/batch_1/items"])
async def test_health_and_request_states_need_an_administrator(admin_client, path):
    client, store = admin_client

    response = await client.get(path)

    assert response.status_code == 401
    assert store.writes == []


@pytest.mark.parametrize("path", ["/admin/batch/health", "/admin/batch/jobs/batch_1/items"])
async def test_health_and_request_states_need_a_database(admin_client, path):
    client, _ = admin_client
    client.app.state.services.batch_store = None

    response = await client.get(path, headers=ADMIN)

    assert response.status_code == 500
    assert response.json()["detail"] == "Database not configured"
