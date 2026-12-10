"""Tests for the batch API router (``/v1/batches``), every target and input.

The store is an in-memory stand-in for ``serving.storage.batch_store`` that keeps
the half of its contract the router uses; the settings are answered by a dict in
place of the database-backed configuration. Running the requests is the worker's
job and is not exercised here.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header, HTTPException
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.batch import admission, config as batch_config_module, targets
from serving.protocols.request_limits import MAX_BODY_VALUES
from serving.servers.auth import verify_api_key, verify_batch_management_identity
from serving.servers.deps import AppServices, get_operational_store
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import batches, files
from serving.storage.batch_store import (
    TERMINAL_BATCH_STATUSES,
    BatchDeleteInProgress,
    BatchLimitExceeded,
    BatchOwnerUnavailable,
)
from tests.fixtures.request_bodies import with_too_many_values

MODEL = "glm-4.7"
ADMIN_MODEL = "admin-model"
CANONICAL_MODEL = "canon-model"
ALIAS_MODEL = "alias-model"

ACTIVE = {"validating", "in_progress", "cancelling"}
OPENAI_BATCH_FIELDS = {
    "id",
    "object",
    "endpoint",
    "errors",
    "input_file_id",
    "completion_window",
    "status",
    "output_file_id",
    "error_file_id",
    "created_at",
    "in_progress_at",
    "expires_at",
    "finalizing_at",
    "completed_at",
    "failed_at",
    "expired_at",
    "cancelling_at",
    "cancelled_at",
    "request_counts",
    "metadata",
}


class _Adapter(BaseAdapter):
    async def chat_completion(self, messages, **params):  # pragma: no cover - never dispatched
        raise AssertionError("the router must not run requests")

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("the router must not run requests")
        yield ""


def _adapter(model_id: str) -> _Adapter:
    return _Adapter(
        ModelConfig(
            id=model_id,
            name=model_id,
            provider="test",
            base_url="http://test",
            # The gateway's own server, so batch work may use it.
            deployment_type="self_hosted",
            context_length=8192,
            max_output_length=4096,
            pricing={"prompt": "0", "completion": "0"},
        )
    )


class FakeBatchStore:
    """In-memory batch store with the router-facing half of the store contract."""

    def __init__(self) -> None:
        self.batches: dict[str, dict[str, Any]] = {}
        self.items: dict[str, list[dict[str, Any]]] = {}
        self.created: list[dict[str, Any]] = []
        self._item_ids = itertools.count(1)
        self._ticks = itertools.count()

    async def create_batch(
        self,
        *,
        batch_id: str,
        user_id: str,
        key_hash: str | None,
        endpoint: str,
        model_ids: list[str],
        items: list[dict[str, Any]],
        metadata: dict[str, Any] | None,
        completion_window_seconds: int | None,
        **options: Any,
    ) -> dict[str, Any]:
        self.options = options
        self.created.append(
            {
                "batch_id": batch_id,
                "user_id": user_id,
                "key_hash": key_hash,
                "endpoint": endpoint,
                "model_ids": model_ids,
                "items": items,
                "metadata": metadata,
                "completion_window_seconds": completion_window_seconds,
            }
        )
        now = datetime(2026, 10, 25, 12, 0, tzinfo=UTC) + timedelta(seconds=next(self._ticks))
        row = {
            "id": batch_id,
            "user_id": user_id,
            "key_hash": key_hash,
            "endpoint": endpoint,
            "status": "validating",
            "model_ids": list(model_ids),
            "request_count": len(items),
            "completed_count": 0,
            "failed_count": 0,
            "metadata": metadata,
            "error": None,
            "cost_usd": 0.0,
            "created_at": now,
            "in_progress_at": None,
            "completed_at": None,
            "failed_at": None,
            "expired_at": None,
            "cancelling_at": None,
            "cancelled_at": None,
            "expires_at": (
                None
                if completion_window_seconds is None
                else now + timedelta(seconds=completion_window_seconds)
            ),
            "paused_until": None,
            "api_surface": options.get("api_surface", "openai_inline"),
            "target": options.get("target", "chat"),
            "schema_version": 2,
            "phase": options.get("phase", "runnable"),
            "protocol_profile": options.get("protocol_profile"),
        }
        self.batches[batch_id] = row
        self.items[batch_id] = [
            {
                "id": next(self._item_ids),
                "custom_id": item["custom_id"],
                "model_id": item["model_id"],
                "request": item["request"],
                "status": "queued",
                "status_code": None,
                "response": None,
                "error": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "cost_usd": None,
                "request_id": None,
                "completed_at": None,
            }
            for item in items
        ]
        return dict(row)

    async def count_active_batches(self, user_id: str) -> int:
        return sum(
            1
            for row in self.batches.values()
            if row["user_id"] == user_id and row["status"] in ACTIVE
        )

    async def precheck_creates_per_hour(self, user_id: str, max_per_hour: int) -> None:
        # Every batch here was created within the hour; the oldest frees a slot in 30 minutes.
        created = sum(1 for row in self.batches.values() if row["user_id"] == user_id)
        if created >= max_per_hour:
            raise BatchLimitExceeded(
                "batches_per_hour", limit=max_per_hour, current=created, retry_after=1799.5
            )

    async def find_idempotent(self, *, owner_id: str, api_surface: str, key: str) -> None:
        return None

    async def get_batch(self, batch_id: str, *, user_id: str | None = None) -> dict | None:
        row = self.batches.get(batch_id)
        if row is None or (user_id is not None and row["user_id"] != user_id):
            return None
        return dict(row)

    async def list_batches(
        self, *, user_id: str, limit: int, after: str | None = None
    ) -> list[dict[str, Any]]:
        rows = sorted(
            (row for row in self.batches.values() if row["user_id"] == user_id),
            key=lambda row: (row["created_at"], row["id"]),
            reverse=True,
        )
        if after is not None:
            ids = [row["id"] for row in rows]
            if after not in ids:
                return []
            rows = rows[ids.index(after) + 1 :]
        return [dict(row) for row in rows[:limit]]

    async def retryable_failed_items(
        self, batch_id: str, codes: frozenset[str]
    ) -> tuple[list[dict[str, Any]], int]:
        failed = [item for item in self.items.get(batch_id, []) if item["status"] == "failed"]
        retryable = [
            {
                "custom_id": item["custom_id"],
                "model_id": item["model_id"],
                "request": item["request"],
            }
            for item in failed
            if (item.get("error") or {}).get("code") in codes
        ]
        return retryable, len(failed) - len(retryable)

    async def result_page(
        self,
        batch_id: str,
        *,
        max_bytes: int,
        after: int = 0,
        limit: int = 200,
        statuses: frozenset[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """As the store pages: by count and by the size of each stored response."""
        items = [
            i
            for i in self.items.get(batch_id, [])
            if i["id"] > after and (statuses is None or i["status"] in statuses)
        ]
        page, total = [], 0
        for item in items[:limit]:
            text = json.dumps(item["response"]) if item["response"] is not None else None
            size = len(text or "")
            if page and total + size > max_bytes:
                break
            page.append(
                {
                    **{
                        k: v
                        for k, v in item.items()
                        if k not in ("model_id", "request", "response")
                    },
                    "response_text": text,
                    "bytes": size,
                }
            )
            total += size
        return page, len(page) < len(items)

    async def cancel_batch(self, batch_id: str, *, user_id: str | None = None) -> dict | None:
        row = self.batches.get(batch_id)
        if row is None or (user_id is not None and row["user_id"] != user_id):
            return None
        if row["status"] in ("validating", "in_progress"):
            now = row["created_at"] + timedelta(minutes=5)
            row["status"] = "cancelling"
            row["cancelling_at"] = now
            for item in self.items[batch_id]:
                if item["status"] == "queued":
                    item["status"] = "cancelled"
            if not any(item["status"] == "running" for item in self.items[batch_id]):
                row["status"] = "cancelled"
                row["cancelled_at"] = now
        return dict(row)

    async def delete_batch(self, batch_id: str, *, user_id: str | None = None) -> bool:
        row = self.batches.get(batch_id)
        if row is None or (user_id is not None and row["user_id"] != user_id):
            return False
        del self.batches[batch_id]
        del self.items[batch_id]
        return True


class FakeScheduler:
    def __init__(self) -> None:
        self.notified = 0

    def notify(self) -> None:
        self.notified += 1


@pytest.fixture
def settings(monkeypatch) -> dict[str, str]:
    """Batch settings as stored values; empty means every default applies."""
    values: dict[str, str] = {}

    def fake_config_value(key: str, default: str | None = None) -> str | None:
        return values.get(key, default)

    monkeypatch.setattr(batch_config_module, "config_value", fake_config_value)
    return values


@pytest.fixture
def users() -> dict[str, dict[str, Any]]:
    """The callers, by API key. Tests change a caller's role in place."""
    return {
        "key-alice": {"user_id": "alice", "role": "internal", "auth_key_hash": "hash-alice"},
        "key-bob": {"user_id": "bob", "role": "internal", "auth_key_hash": "hash-bob"},
        "key-carol": {"user_id": "carol", "role": "pro", "auth_key_hash": "hash-carol"},
        "key-dave": {"user_id": "dave", "role": "free", "auth_key_hash": "hash-dave"},
        "key-root": {"user_id": "root", "role": "admin", "auth_key_hash": "hash-root"},
    }


@pytest.fixture
def store() -> FakeBatchStore:
    return FakeBatchStore()


@pytest.fixture
def scheduler() -> FakeScheduler:
    return FakeScheduler()


@pytest.fixture
def services(store, scheduler) -> AppServices:
    router = FixedRouter()
    router.register_route(MODEL, [(_adapter(MODEL), 1.0)])
    # Embedding admission reads its own access gate, not the chat route above.
    router.register_embedding_route(MODEL, [(_adapter(MODEL), 1.0)], required_role="free")
    router.register_route(ADMIN_MODEL, [(_adapter(ADMIN_MODEL), 1.0)], required_role="admin")
    router.register_route(
        CANONICAL_MODEL, [(_adapter(CANONICAL_MODEL), 1.0)], aliases=[ALIAS_MODEL]
    )
    return AppServices(router=router, batch_store=store, batch_scheduler=scheduler)


@pytest.fixture
def audit_log() -> SimpleNamespace:
    """The operational store an administrator's access to another owner's batch is audited in."""
    return SimpleNamespace(log_admin_action=AsyncMock())


@pytest.fixture
def app(services, users, settings, audit_log) -> FastAPI:
    app = FastAPI(title="Batches Test App")
    app.state.services = services
    app.dependency_overrides[get_operational_store] = lambda: audit_log

    async def fake_verify(authorization: str | None = Header(None)) -> dict[str, Any]:
        key = (authorization or "").removeprefix("Bearer ")
        if key not in users:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return {"authenticated": True, **users[key]}

    app.dependency_overrides[verify_api_key] = fake_verify
    # Every batch route authenticates without the daily quota gate.
    app.dependency_overrides[verify_batch_management_identity] = fake_verify
    install_error_handlers(app)
    app.include_router(batches.router)
    return app


@pytest_asyncio.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _auth(key: str = "key-alice") -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _chat(model: str = MODEL, **extra: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hello"}], **extra}


def _request(custom_id: str, body: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "custom_id": custom_id,
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": body if body is not None else _chat(),
        **extra,
    }


def _body(count: int = 1, **extra: Any) -> dict[str, Any]:
    return {"requests": [_request(f"req-{i}") for i in range(count)], **extra}


def _message(response) -> str:
    return response.json()["error"]["message"]


async def _create(client, key: str = "key-alice", body: dict[str, Any] | None = None):
    response = await client.post("/v1/batches", json=body or _body(), headers=_auth(key))
    assert response.status_code == 200, response.text
    return response.json()


# --- the surface exists only with a store and BATCH_ENABLED on ----------------

ROUTES = [
    ("POST", "/v1/batches"),
    ("GET", "/v1/batches"),
    ("GET", "/v1/batches/batch_x"),
    ("POST", "/v1/batches/batch_x/cancel"),
    ("POST", "/v1/batches/batch_x/retry-failed"),
    ("DELETE", "/v1/batches/batch_x"),
    ("GET", "/v1/batches/batch_x/results"),
]


@pytest.mark.parametrize("unavailable", ["disabled", "missing-store"])
@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_unavailable_surface_is_404_before_authentication(
    client, settings, services, unavailable, method, path
):
    if unavailable == "disabled":
        settings["BATCH_ENABLED"] = "0"
    else:
        services.batch_store = None

    response = await client.request(method, path)

    assert response.status_code == 404
    assert _message(response) == "Batch inference is not available on this gateway"


@pytest.mark.parametrize("unavailable", ["disabled", "missing-store"])
@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("POST", "/v1/batches", {"content": b"{not json"}),
        ("GET", "/v1/batches", {"params": {"limit": "not-an-integer"}}),
        (
            "GET",
            "/v1/batches/batch_x/results",
            {"params": {"limit": "not-an-integer", "after": "not-a-result-id"}},
        ),
    ],
    ids=["malformed-create-body", "invalid-list-query", "invalid-results-query"],
)
async def test_unavailable_surface_is_404_before_request_validation(
    client, settings, services, unavailable, method, path, kwargs
):
    if unavailable == "disabled":
        settings["BATCH_ENABLED"] = "0"
    else:
        services.batch_store = None

    response = await client.request(method, path, headers=_auth(), **kwargs)

    assert response.status_code == 404
    assert _message(response) == "Batch inference is not available on this gateway"


async def test_disabled_surface_is_404_before_create_quota(client, settings, store, monkeypatch):
    settings["BATCH_ENABLED"] = "0"

    async def unexpected_quota_check(_user_id):
        raise AssertionError("create quota must not run for an unavailable surface")

    monkeypatch.setattr(store, "count_active_batches", unexpected_quota_check)

    response = await client.post("/v1/batches", json=_body(), headers=_auth())

    assert response.status_code == 404


async def test_enabled_surface_still_requires_authentication(client):
    response = await client.get("/v1/batches")

    assert response.status_code == 401
    assert _message(response) == "Invalid API key"


# --- who may create -------------------------------------------------------------


@pytest.mark.parametrize("key", ["key-carol", "key-dave"])
async def test_creating_needs_the_internal_role_by_default(client, store, key):
    response = await client.post("/v1/batches", json=_body(), headers=_auth(key))

    assert response.status_code == 403
    assert "'internal'" in _message(response)
    assert store.created == []


@pytest.mark.parametrize("key", ["key-alice", "key-root"])
async def test_internal_and_admin_callers_may_create(client, key):
    batch = await _create(client, key)

    assert batch["status"] == "validating"


async def test_a_lower_min_role_lets_pro_callers_create(client, settings):
    settings["BATCH_MIN_ROLE"] = "pro"

    await _create(client, "key-carol")
    response = await client.post("/v1/batches", json=_body(), headers=_auth("key-dave"))

    assert response.status_code == 403


async def test_a_demoted_owner_can_still_read_cancel_and_delete(client, users):
    batch = await _create(client, "key-alice")
    users["key-alice"]["role"] = "free"
    path = f"/v1/batches/{batch['id']}"

    assert (await client.post("/v1/batches", json=_body(), headers=_auth())).status_code == 403
    assert (await client.get(path, headers=_auth())).status_code == 200
    listed = await client.get("/v1/batches", headers=_auth())
    assert [b["id"] for b in listed.json()["data"]] == [batch["id"]]
    assert (await client.get(f"{path}/results", headers=_auth())).status_code == 200
    cancelled = await client.post(f"{path}/cancel", headers=_auth())
    assert cancelled.json()["status"] == "cancelled"
    assert (await client.delete(path, headers=_auth())).status_code == 200


class _CountedBody:
    """A request body that records how many bytes of it were read."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.read = 0

    async def __aiter__(self):
        for start in range(0, len(self.payload), 4096):
            chunk = self.payload[start : start + 4096]
            self.read += len(chunk)
            yield chunk


async def test_a_caller_who_may_not_create_uploads_nothing_with_an_idempotency_key(client, store):
    body = _CountedBody(json.dumps(_body(count=50)).encode())
    headers = {**_auth("key-dave"), "Idempotency-Key": "k", "content-type": "application/json"}

    response = await client.post("/v1/batches", content=body, headers=headers)

    assert response.status_code == 403
    assert body.read == 0
    assert store.created == []


async def test_a_demoted_owner_still_gets_the_batch_its_key_created(client, store, users):
    batch = await _create(client, "key-alice")
    digest = admission.request_digest(
        "openai_inline",
        requests=[_request("req-0")],
        metadata=None,
    )
    records = {("alice", "openai_inline", "k"): batch["id"]}

    async def find_idempotent(*, owner_id: str, api_surface: str, key: str):
        batch_id = records.get((owner_id, api_surface, key))
        if batch_id is None:
            return None
        return {"batch_id": batch_id, "request_digest": digest, "deleted": False}

    store.find_idempotent = find_idempotent
    users["key-alice"]["role"] = "free"

    replay = await client.post(
        "/v1/batches", json=_body(), headers={**_auth(), "Idempotency-Key": "k"}
    )
    other = await client.post(
        "/v1/batches", json=_body(), headers={**_auth(), "Idempotency-Key": "other"}
    )

    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == batch["id"]
    assert other.status_code == 403
    assert len(store.created) == 1


async def test_a_key_used_for_a_file_batch_conflicts_with_an_inline_batch(client, store):
    async def find_idempotent(*, owner_id: str, api_surface: str, key: str):
        if (owner_id, api_surface, key) != ("alice", "openai_file", "k"):
            return None
        return {"batch_id": "batch_file", "request_digest": "file-digest", "deleted": False}

    store.find_idempotent = find_idempotent

    response = await client.post(
        "/v1/batches", json=_body(), headers={**_auth(), "Idempotency-Key": "k"}
    )

    assert response.status_code == 409, response.text
    assert store.created == []


def _count_digests(monkeypatch) -> list[str]:
    """Record the surface of every request digest the router computes."""
    computed: list[str] = []
    real = admission.request_digest

    def counted(surface: str, **parts: Any) -> str:
        computed.append(surface)
        return real(surface, **parts)

    monkeypatch.setattr(admission, "request_digest", counted)
    return computed


async def test_a_create_without_an_idempotency_key_computes_no_digest(client, store, monkeypatch):
    computed = _count_digests(monkeypatch)

    await _create(client, body=_body(count=3))

    assert computed == []
    assert store.options["idempotency"] is None


async def test_a_create_with_an_idempotency_key_still_replays(client, store, monkeypatch):
    computed = _count_digests(monkeypatch)
    headers = {**_auth(), "Idempotency-Key": "k"}

    first = await client.post("/v1/batches", json=_body(), headers=headers)
    assert first.status_code == 200, first.text
    recorded = store.options["idempotency"]
    assert recorded["key"] == "k"

    async def find_idempotent(*, owner_id: str, api_surface: str, key: str):
        if (owner_id, api_surface, key) != ("alice", "openai_inline", "k"):
            return None
        return {
            "batch_id": first.json()["id"],
            "request_digest": recorded["digest"],
            "deleted": False,
        }

    store.find_idempotent = find_idempotent

    replay = await client.post("/v1/batches", json=_body(), headers=headers)
    changed = await client.post("/v1/batches", json=_body(count=2), headers=headers)

    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]
    assert changed.status_code == 409, changed.text
    assert len(store.created) == 1
    assert computed == ["openai_inline"] * 3


@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/v1/batches"), ("GET", "/v1/batches")], ids=["create", "list"]
)
async def test_x_on_behalf_of_is_refused(client, store, method, path):
    response = await client.request(
        method, path, json=_body(), headers={**_auth(), "X-On-Behalf-Of": "bob"}
    )

    assert response.status_code == 400
    assert "X-On-Behalf-Of" in _message(response)
    assert store.created == []


# --- the body cap -----------------------------------------------------------------


def _oversized_body() -> bytes:
    """A valid create body just over 1 MiB, the smallest cap BATCH_MAX_BODY_MB allows."""
    padding = "x" * (1024 * 1024)
    return json.dumps(_body(1, metadata={"note": "n"}) | {"padding": padding}).encode()


async def test_a_declared_length_over_the_cap_is_refused_unread(app, settings):
    settings["BATCH_MAX_BODY_MB"] = "1"
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        raise AssertionError("the body was read")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/batches",
        "raw_path": b"/v1/batches",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", b"Bearer key-alice"),
            (b"content-type", b"application/json"),
            (b"content-length", str(1024 * 1024 + 1).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("test", 80),
    }
    await app(scope, receive, send)

    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert start["status"] == 413
    assert "1 MiB" in json.loads(body)["error"]["message"]


async def test_a_body_with_a_length_over_the_cap_is_refused(client, settings, store):
    settings["BATCH_MAX_BODY_MB"] = "1"

    response = await client.post("/v1/batches", content=_oversized_body(), headers=_auth())

    assert response.status_code == 413
    assert store.created == []


async def test_a_streamed_body_over_the_cap_is_refused_without_reading_it_all(
    client, settings, store
):
    settings["BATCH_MAX_BODY_MB"] = "1"
    raw = _oversized_body()
    chunk = 64 * 1024
    yielded = 0

    async def stream():
        nonlocal yielded
        for start in range(0, len(raw), chunk):
            yielded += 1
            yield raw[start : start + chunk]
        # Twice as much again, which a reader that stops at the cap never asks for.
        for _ in range(len(raw) // chunk):
            yielded += 1
            yield b" " * chunk

    response = await client.post("/v1/batches", content=stream(), headers=_auth())

    assert response.status_code == 413
    assert yielded <= len(raw) // chunk + 2
    assert store.created == []


async def test_a_body_under_the_cap_is_accepted(client, settings):
    settings["BATCH_MAX_BODY_MB"] = "1"

    await _create(client)


# --- validating the body ----------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"{not json", "not valid JSON"),
        (b'{"requests": [], "x": NaN}', "not valid JSON"),
        (b'{"requests": [], "x": -Infinity}', "not valid JSON"),
        (b"\xff\xfe\xfd", "not valid JSON"),
        (b"[]", "Invalid batch request body"),
        (b'{"requests": []}', "requests"),
        (b"{}", "requests: Field required"),
    ],
    ids=["syntax", "nan", "infinity", "not-unicode", "not-an-object", "empty", "no-requests"],
)
async def test_an_unreadable_body_is_400(client, store, content, expected):
    response = await client.post("/v1/batches", content=content, headers=_auth())

    assert response.status_code == 400
    assert expected in _message(response)
    assert store.created == []


def _nested_create(levels: int) -> bytes:
    """A create body nesting arrays and objects exactly *levels* deep, written as text."""
    lists = levels - 4  # the body, its requests, the request and the request's body
    request = json.dumps(_request("req-0", _chat(metadata="DEEP")))
    return ('{"requests": [' + request.replace('"DEEP"', "[" * lists + "]" * lists) + "]}").encode()


class _Decodes:
    """``json`` for the batches router, recording the length of each body it decodes."""

    def __init__(self) -> None:
        self.decoded: list[int] = []

    def loads(self, text: Any, **kwargs: Any) -> Any:
        self.decoded.append(len(text))
        return json.loads(text, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(json, name)


async def test_a_body_of_too_many_values_is_413_before_it_is_decoded(client, store, monkeypatch):
    """Decoded whole, on the event loop: held to what any request body may hold."""
    decodes = _Decodes()
    monkeypatch.setattr(batches, "json", decodes)

    response = await client.post(
        "/v1/batches", content=with_too_many_values(_body(2)), headers=_auth()
    )

    assert response.status_code == 413
    assert _message(response) == (
        f"Request body holds too many JSON values: more than {MAX_BODY_VALUES}, as any request"
        " body may hold; split the requests into several batches, or upload them as a JSONL"
        " file and create the batch with its input_file_id"
    )
    assert decodes.decoded == []
    assert store.created == []


async def test_a_body_nested_to_the_depth_limit_is_accepted(client, store):
    response = await client.post(
        "/v1/batches", content=_nested_create(admission.MAX_JSON_DEPTH), headers=_auth()
    )

    assert response.status_code == 200, response.text
    assert len(store.created) == 1


@pytest.mark.parametrize(
    "levels", [admission.MAX_JSON_DEPTH + 1, 100_000], ids=["past-the-limit", "past-json"]
)
async def test_a_body_nested_past_the_depth_limit_is_400(client, store, levels):
    response = await client.post("/v1/batches", content=_nested_create(levels), headers=_auth())

    assert response.status_code == 400
    assert _message(response) == "Request body nests arrays and objects more than 128 levels deep"
    assert store.created == []


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda r: r.update(custom_id=""), "custom_id"),
        (lambda r: r.pop("custom_id"), "custom_id: Field required"),
        (lambda r: r.update(method="GET"), "method"),
        (lambda r: r.update(body="hello"), "body"),
    ],
    ids=["empty-custom-id", "no-custom-id", "method", "body-not-object"],
)
async def test_a_malformed_request_is_400_and_names_its_position(client, store, mutate, expected):
    body = _body(3)
    mutate(body["requests"][1])

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert _message(response).startswith("requests[1]")
    assert expected in _message(response)
    assert store.created == []


@pytest.mark.parametrize(
    ("custom_id", "expected"),
    [("x" * 513, "at most 512 characters"), ("a\u0000b", "NUL character")],
    ids=["too-long", "nul"],
)
async def test_an_unstorable_custom_id_is_400(client, store, custom_id, expected):
    body = {"requests": [_request("ok"), _request(custom_id)]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert _message(response).startswith("requests[1]")
    assert "custom_id" in _message(response)
    assert expected in _message(response)
    assert store.created == []


async def test_a_custom_id_of_512_characters_is_accepted(client, store):
    await _create(client, body={"requests": [_request("x" * 512)]})

    assert store.created[0]["items"][0]["custom_id"] == "x" * 512


async def test_a_body_the_store_refuses_is_400(client, store, monkeypatch):
    async def refusing_create(**kwargs):
        raise ValueError("custom_id 'a' appears more than once")

    monkeypatch.setattr(store, "create_batch", refusing_create)

    response = await client.post("/v1/batches", json=_body(), headers=_auth())

    assert response.status_code == 400
    assert _message(response).startswith("Invalid batch: a custom_id is repeated")
    # The store's own words stay in the log, not the response.
    assert "appears more than once" not in response.text


async def test_create_is_401_if_the_owner_becomes_unavailable(client, store, monkeypatch):
    async def owner_unavailable(**kwargs):
        raise BatchOwnerUnavailable(kwargs["user_id"])

    monkeypatch.setattr(store, "create_batch", owner_unavailable)

    response = await client.post("/v1/batches", json=_body(), headers=_auth())

    assert response.status_code == 401
    assert _message(response) == "Invalid or expired API key"
    assert store.created == []


async def test_a_duplicate_custom_id_is_400(client, store):
    body = {"requests": [_request("same"), _request("other"), _request("same")]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert _message(response).startswith("requests[2] (custom_id 'same')")
    assert "not unique" in _message(response)
    assert store.created == []


async def test_every_request_must_name_the_batchs_one_url(client, store):
    body = {"requests": [_request("a"), _request("b", url="/v1/embeddings")]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert "custom_id 'b'" in _message(response)
    assert "/v1/chat/completions" in _message(response)


async def test_an_unknown_url_lists_every_target(client, store):
    body = {"requests": [_request("a", url="/v1/completions")]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    for url in ("/v1/chat/completions", "/v1/embeddings", "/v1/messages", "/v1/responses"):
        assert url in _message(response)


async def test_method_and_url_default_to_a_chat_completion(client, store):
    body = {"requests": [{"custom_id": "a", "body": _chat()}]}

    await _create(client, body=body)

    assert store.created[0]["endpoint"] == "/v1/chat/completions"


async def test_a_streaming_request_is_400(client, store):
    body = {"requests": [_request("a", _chat(stream=True))]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert "custom_id 'a'" in _message(response)
    assert "stream" in _message(response)


@pytest.mark.parametrize(
    "chat",
    [
        {"model": MODEL},
        {"model": MODEL, "messages": "hello"},
        {"model": MODEL, "messages": [{"role": "robot", "content": "hi"}]},
        _chat(temperature=5),
        {"messages": [{"role": "user", "content": "hi"}]},
    ],
    ids=["no-messages", "messages-not-list", "bad-role", "temperature", "no-model"],
)
async def test_an_invalid_chat_body_is_400(client, store, chat):
    body = {"requests": [_request("ok"), _request("bad", chat)]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert _message(response).startswith("requests[1] (custom_id 'bad')")
    assert "not a valid chat completion request" in _message(response)
    assert store.created == []


async def test_an_unknown_model_is_400(client, store):
    body = {"requests": [_request("a", _chat("no-such-model"))]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert _message(response) == "requests[0] (custom_id 'a'): Model 'no-such-model' not found"


async def test_a_model_above_the_callers_role_reads_as_unknown(client, store):
    body = {"requests": [_request("a", _chat(ADMIN_MODEL))]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert _message(response) == f"requests[0] (custom_id 'a'): Model '{ADMIN_MODEL}' not found"
    assert store.created == []


async def test_a_model_the_caller_disabled_reads_as_unknown(client, users, store):
    users["key-alice"]["disabled_models"] = [MODEL]

    response = await client.post("/v1/batches", json=_body(), headers=_auth())

    assert response.status_code == 400
    assert f"Model '{MODEL}' not found" in _message(response)


async def test_an_admin_may_batch_an_admin_model(client, store):
    await _create(client, "key-root", {"requests": [_request("a", _chat(ADMIN_MODEL))]})

    assert store.created[0]["model_ids"] == [ADMIN_MODEL]


@pytest.mark.parametrize("model", ["auto", "auto-fast"])
async def test_auto_models_are_refused_with_their_own_message(client, store, model):
    body = {"requests": [_request("a", _chat(model))]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 400
    assert "auto models" in _message(response)
    assert store.created == []


async def test_an_auto_name_served_by_auto_mode_is_refused_even_if_registered(
    client, services, monkeypatch
):
    services.router.register_route("auto-legacy", [(_adapter("auto-legacy"), 1.0)])
    body = {"requests": [_request("a", _chat("auto-legacy"))]}

    async def served_by_auto(model, _services):
        return object()

    # Model admission (auto models included) lives with the targets now.
    monkeypatch.setattr(targets, "auto_mode_for", served_by_auto)
    refused = await client.post("/v1/batches", json=body, headers=_auth())

    async def not_served_by_auto(model, _services):
        return None

    monkeypatch.setattr(targets, "auto_mode_for", not_served_by_auto)
    accepted = await client.post("/v1/batches", json=body, headers=_auth())

    assert refused.status_code == 400
    assert "auto models" in _message(refused)
    assert accepted.status_code == 200


async def test_too_many_requests_is_400(client, settings, store):
    settings["BATCH_MAX_REQUESTS"] = "2"

    response = await client.post("/v1/batches", json=_body(3), headers=_auth())

    assert response.status_code == 400
    assert "at most 2 requests" in _message(response)
    assert store.created == []


async def test_metadata_follows_openai_limits(client, store):
    too_many = {f"k{i}": "v" for i in range(17)}
    long_value = {"k": "v" * 513}
    not_a_string = {"k": 1}

    for metadata in (too_many, long_value, not_a_string):
        response = await client.post("/v1/batches", json=_body(metadata=metadata), headers=_auth())
        assert response.status_code == 400, metadata
        assert "metadata" in _message(response)
    assert store.created == []


# --- what is stored, and what is returned --------------------------------------------


async def test_create_stores_every_request_as_sent(client, store, scheduler):
    body = {
        "requests": [
            _request("first", _chat(temperature=0.2, metadata={"session_id": "s"})),
            _request("second", _chat(ALIAS_MODEL)),
        ],
        "metadata": {"project": "eval"},
    }

    batch = await _create(client, body=body)

    (created,) = store.created
    assert created["batch_id"] == batch["id"]
    assert batch["id"].startswith("batch_")
    assert created["user_id"] == "alice"
    assert created["endpoint"] == "/v1/chat/completions"
    assert created["metadata"] == {"project": "eval"}
    assert created["completion_window_seconds"] == 24 * 3600
    assert [item["custom_id"] for item in created["items"]] == ["first", "second"]
    assert [item["request"] for item in created["items"]] == [r["body"] for r in body["requests"]]
    assert scheduler.notified == 1


async def test_an_alias_is_stored_under_its_canonical_model(client, store):
    body = {"requests": [_request("a", _chat(ALIAS_MODEL)), _request("b", _chat(CANONICAL_MODEL))]}

    await _create(client, body=body)

    (created,) = store.created
    assert [item["model_id"] for item in created["items"]] == [CANONICAL_MODEL, CANONICAL_MODEL]
    assert created["items"][0]["request"]["model"] == ALIAS_MODEL
    assert created["model_ids"] == [CANONICAL_MODEL]


async def test_a_batch_may_mix_models(client, store):
    body = {"requests": [_request("a", _chat(MODEL)), _request("b", _chat(ALIAS_MODEL))]}

    await _create(client, body=body)

    assert store.created[0]["model_ids"] == sorted([MODEL, CANONICAL_MODEL])


async def test_the_batch_object_is_openai_shaped(client, settings):
    settings["BATCH_COMPLETION_WINDOW_HOURS"] = "48"

    batch = await _create(client, body=_body(3, metadata={"project": "eval"}))

    assert set(batch) >= OPENAI_BATCH_FIELDS
    assert batch["object"] == "batch"
    assert batch["endpoint"] == "/v1/chat/completions"
    assert batch["completion_window"] == "48h"
    assert batch["expires_at"] - batch["created_at"] == 48 * 3600
    assert batch["request_counts"] == {"total": 3, "completed": 0, "failed": 0}
    assert batch["metadata"] == {"project": "eval"}
    for field in ("errors", "input_file_id", "output_file_id", "error_file_id", "finalizing_at"):
        assert batch[field] is None
    assert batch["in_progress_at"] is None
    assert batch["cost_usd"] == 0.0
    assert batch["error"] is None


async def test_a_window_of_zero_hours_creates_a_batch_that_never_expires(client, store, settings):
    settings["BATCH_COMPLETION_WINDOW_HOURS"] = "0"

    batch = await _create(client, body=_body(2))

    (created,) = store.created
    assert created["completion_window_seconds"] is None
    assert batch["expires_at"] is None
    assert batch["completion_window"] == "none"

    fetched = await client.get(f"/v1/batches/{batch['id']}", headers=_auth())
    assert fetched.status_code == 200
    assert fetched.json()["expires_at"] is None
    listed = await client.get("/v1/batches", headers=_auth())
    assert listed.status_code == 200
    assert [b["expires_at"] for b in listed.json()["data"]] == [None]


def test_a_file_batch_with_no_window_still_reports_the_protocol_s_window():
    created = datetime(2026, 11, 6, tzinfo=UTC)
    config = batch_config_module.BatchConfig(completion_window_hours=0)
    row = {"id": "batch_x", "created_at": created, "expires_at": None, "status": "in_progress"}

    file_batch = batches.batch_object({**row, "api_surface": "openai_file"}, config)
    inline = batches.batch_object({**row, "api_surface": "openai_inline"}, config)

    assert (file_batch.completion_window, file_batch.expires_at) == ("24h", None)
    assert (inline.completion_window, inline.expires_at) == ("none", None)
    windowed = batches.batch_object(
        {**row, "api_surface": "openai_inline", "expires_at": created + timedelta(hours=48)},
        config,
    )
    assert windowed.completion_window == "48h"


async def test_the_key_hash_is_stored_but_never_returned(client, store):
    batch = await _create(client)
    path = f"/v1/batches/{batch['id']}"

    responses = [
        await client.get(path, headers=_auth()),
        await client.get("/v1/batches", headers=_auth()),
        await client.post(f"{path}/cancel", headers=_auth()),
    ]

    assert store.created[0]["key_hash"] == "hash-alice"
    assert "key_hash" not in batch
    assert "user_id" not in batch
    for response in responses:
        assert response.status_code == 200
        assert "hash-alice" not in response.text
        assert "key_hash" not in response.text
        assert "user_id" not in response.text


async def test_an_anonymous_caller_on_an_auth_disabled_gateway_stores_no_key(client, users, store):
    users["anon"] = {"user_id": "anonymous", "role": "admin", "authenticated": False}

    await _create(client, "anon")

    assert store.created[0]["user_id"] == "anonymous"
    assert store.created[0]["key_hash"] is None


async def test_a_caller_at_the_active_batch_limit_gets_429(client, settings, store):
    settings["BATCH_MAX_ACTIVE_PER_USER"] = "2"
    first = await _create(client)
    await _create(client)

    refused = await client.post("/v1/batches", json=_body(), headers=_auth())
    others = await client.post("/v1/batches", json=_body(), headers=_auth("key-bob"))
    await client.post(f"/v1/batches/{first['id']}/cancel", headers=_auth())
    after_cancel = await client.post("/v1/batches", json=_body(), headers=_auth())

    assert refused.status_code == 429
    assert "at most 2" in _message(refused)
    assert others.status_code == 200
    assert after_cancel.status_code == 200


async def test_a_caller_over_the_hourly_limit_is_refused_before_the_body_is_read(
    client, settings, store
):
    settings["BATCH_MAX_CREATES_PER_HOUR"] = "1"
    await _create(client)

    # Not JSON: read and parsed, it would be a 400.
    refused = await client.post("/v1/batches", content=b"{not json", headers=_auth())
    others = await client.post("/v1/batches", json=_body(), headers=_auth("key-bob"))

    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "1800"
    assert _message(refused) == (
        "Too many batches created: at most 1 may be created in an hour; try again in 1800 seconds"
    )
    assert others.status_code == 200
    assert len(store.created) == 2


async def test_the_limit_is_checked_again_before_the_insert(client, settings, store, monkeypatch):
    settings["BATCH_MAX_ACTIVE_PER_USER"] = "1"
    counts = iter([0, 1])

    async def racing_count(user_id: str) -> int:
        return next(counts)

    monkeypatch.setattr(store, "count_active_batches", racing_count)

    response = await client.post("/v1/batches", json=_body(), headers=_auth())

    assert response.status_code == 429
    assert store.created == []


async def test_create_works_without_a_running_worker(client, services, store):
    services.batch_scheduler = None

    await _create(client)

    assert len(store.created) == 1


async def test_a_worker_that_cannot_be_woken_does_not_fail_the_create(client, scheduler, store):
    def broken_notify() -> None:
        raise RuntimeError("worker gone")

    scheduler.notify = broken_notify

    await _create(client)

    assert len(store.created) == 1


# --- every target is a standard batch target -------------------------------------

_TARGET_BODIES = {
    "/v1/chat/completions": _chat(),
    "/v1/embeddings": {"model": MODEL, "input": "hello"},
    "/v1/responses": {"model": MODEL, "input": "hello"},
}


@pytest.mark.parametrize("retired_flag", [None, "0", "false", "1"])
@pytest.mark.parametrize("url", sorted(_TARGET_BODIES))
async def test_every_target_is_accepted_without_any_opt_in(
    client, services, settings, store, url, retired_flag
):
    """BATCH_EXPANSION_ENABLED is retired: a value left behind, off or on, changes nothing."""
    services.embedding_adapters = {MODEL: _adapter(MODEL)}
    # An embedding model is admitted only with the access gate the registry records.
    services.router.register_embedding_route(MODEL, [(services.embedding_adapters[MODEL], 1.0)])
    if retired_flag is not None:
        settings["BATCH_EXPANSION_ENABLED"] = retired_flag
    body = {"requests": [_request("only", _TARGET_BODIES[url], url=url)]}

    batch = await _create(client, body=body)

    assert batch["endpoint"] == url
    assert store.created[-1]["endpoint"] == url


@pytest.mark.parametrize("url", sorted(_TARGET_BODIES))
async def test_turning_batches_off_still_refuses_every_target(client, services, settings, url):
    services.embedding_adapters = {MODEL: _adapter(MODEL)}
    settings["BATCH_ENABLED"] = "0"
    body = {"requests": [_request("only", _TARGET_BODIES[url], url=url)]}

    response = await client.post("/v1/batches", json=body, headers=_auth())

    assert response.status_code == 404


async def test_the_min_role_still_applies_to_every_target(client, services, store):
    services.embedding_adapters = {MODEL: _adapter(MODEL)}
    for url, request_body in _TARGET_BODIES.items():
        body = {"requests": [_request("only", request_body, url=url)]}
        response = await client.post("/v1/batches", json=body, headers=_auth("key-carol"))
        assert response.status_code == 403, url
    assert store.created == []


# --- the Messages target -----------------------------------------------------------


def _messages(model: str = MODEL, **extra: Any) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hello"}],
        **extra,
    }


def _messages_batch(*bodies: dict[str, Any], **envelope: Any) -> dict[str, Any]:
    requests = [
        _request(f"m-{i}", body, url="/v1/messages")
        for i, body in enumerate(bodies or [_messages()])
    ]
    return {"requests": requests, **envelope}


def _versioned(version: str, key: str = "key-alice") -> dict[str, str]:
    """The headers of a Messages create: the version travels in ``anthropic-version``."""
    return {**_auth(key), "anthropic-version": version}


@pytest.mark.parametrize("version", ["2023-06-01", "2026-10-21"])
async def test_a_messages_batch_is_created_on_v1_batches_with_its_version(client, store, version):
    response = await client.post("/v1/batches", json=_messages_batch(), headers=_versioned(version))
    assert response.status_code == 200, response.text
    batch = response.json()

    assert batch["object"] == "batch" and batch["endpoint"] == "/v1/messages"
    assert batch["anthropic_version"] == version
    assert batch["id"].startswith("batch_")
    assert store.options["target"] == "messages"
    assert store.options["api_surface"] == "openai_inline"
    assert store.options["protocol_profile"] == version
    # The body is stored as sent: never converted to a chat request.
    assert store.created[0]["items"][0]["request"] == _messages()


async def test_the_version_header_is_read_without_surrounding_whitespace(client, store):
    response = await client.post(
        "/v1/batches", json=_messages_batch(), headers=_versioned("  2026-10-21 ")
    )

    assert response.status_code == 200, response.text
    assert store.options["protocol_profile"] == "2026-10-21"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, "needs this header"),
        ({"anthropic-version": "   "}, "needs this header"),
        ({"anthropic-version": "2099-01-01"}, "'2099-01-01' is not supported"),
    ],
)
async def test_a_messages_batch_needs_a_known_version_header(client, store, headers, expected):
    response = await client.post(
        "/v1/batches", json=_messages_batch(), headers={**_auth(), **headers}
    )

    assert response.status_code == 400
    assert expected in _message(response)
    assert store.created == []


@pytest.mark.parametrize("value", ["2023-06-01", None, ""])
async def test_the_obsolete_body_version_field_is_refused_never_ignored(client, store, value):
    """Even beside a valid header, and even null: the envelope would otherwise drop it."""
    response = await client.post(
        "/v1/batches",
        json=_messages_batch(anthropic_version=value),
        headers=_versioned("2023-06-01"),
    )

    assert response.status_code == 400
    assert "not accepted in the body" in _message(response)
    assert "anthropic-version header" in _message(response)
    assert store.created == []


async def test_a_known_version_the_setting_does_not_allow_cannot_create(client, settings, store):
    settings["BATCH_ANTHROPIC_VERSIONS"] = "2023-06-01"

    response = await client.post(
        "/v1/batches", json=_messages_batch(), headers=_versioned("2026-10-21")
    )

    assert response.status_code == 400
    assert "use one of 2023-06-01" in _message(response)
    assert store.created == []


@pytest.mark.parametrize("url", sorted(_TARGET_BODIES))
async def test_only_a_messages_batch_takes_a_version(client, services, store, url):
    services.embedding_adapters = {MODEL: _adapter(MODEL)}
    services.router.register_embedding_route(MODEL, [(services.embedding_adapters[MODEL], 1.0)])
    body = {"requests": [_request("only", _TARGET_BODIES[url], url=url)]}

    in_header = await client.post("/v1/batches", json=body, headers=_versioned("2023-06-01"))
    in_body = await client.post(
        "/v1/batches", json={**body, "anthropic_version": "2023-06-01"}, headers=_auth()
    )

    assert in_header.status_code == 400
    assert "only a /v1/messages batch takes one" in _message(in_header)
    assert in_body.status_code == 400 and "not accepted in the body" in _message(in_body)
    assert store.created == []
    # A blank header is no header.
    blank = await client.post(
        "/v1/batches", json=body, headers={**_auth(), "anthropic-version": " "}
    )
    assert blank.status_code == 200, blank.text


async def test_a_file_batch_follows_the_same_version_rules_before_the_file_is_read(client, store):
    file_batch = {"input_file_id": "file-x", "completion_window": "24h"}
    missing = await client.post(
        "/v1/batches", json={**file_batch, "endpoint": "/v1/messages"}, headers=_auth()
    )
    on_chat = await client.post(
        "/v1/batches",
        json={**file_batch, "endpoint": "/v1/chat/completions"},
        headers=_versioned("2023-06-01"),
    )
    in_body = await client.post(
        "/v1/batches",
        json={**file_batch, "endpoint": "/v1/messages", "anthropic_version": "2023-06-01"},
        headers=_versioned("2023-06-01"),
    )

    assert missing.status_code == 400 and "needs this header" in _message(missing)
    assert on_chat.status_code == 400 and "only a /v1/messages" in _message(on_chat)
    assert in_body.status_code == 400 and "not accepted in the body" in _message(in_body)
    assert store.created == []


async def test_betas_are_refused_whatever_the_version(client, store):
    headers = {**_versioned("2023-06-01"), "anthropic-beta": "files-api-2025-04-14"}

    beta = await client.post("/v1/batches", json=_messages_batch(), headers=headers)

    assert beta.status_code == 400 and "anthropic-beta" in _message(beta)
    assert store.created == []


async def test_management_needs_no_version_header(client, store):
    created = await client.post(
        "/v1/batches", json=_messages_batch(), headers=_versioned("2023-06-01")
    )
    batch_id = created.json()["id"]

    for method, path in (
        ("GET", "/v1/batches"),
        ("GET", f"/v1/batches/{batch_id}"),
        ("GET", f"/v1/batches/{batch_id}/results"),
        ("POST", f"/v1/batches/{batch_id}/cancel"),
        ("DELETE", f"/v1/batches/{batch_id}"),
    ):
        response = await client.request(method, path, headers=_auth())
        assert response.status_code == 200, (method, path, response.text)


async def test_each_version_applies_its_own_rules_to_every_request(client, store):
    sampled = _messages(temperature=0.5)

    old = await client.post(
        "/v1/batches", json=_messages_batch(sampled), headers=_versioned("2023-06-01")
    )
    new = await client.post(
        "/v1/batches",
        json=_messages_batch(_messages(), sampled),
        headers=_versioned("2026-10-21"),
    )

    assert old.status_code == 200, old.text
    assert new.status_code == 400
    assert "custom_id 'm-1'" in _message(new) and "temperature" in _message(new)
    assert len(store.created) == 1


@pytest.mark.parametrize(
    "extra",
    [
        {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
        {"mcp_servers": [{"url": "https://mcp.example"}]},
        {"stream": True},
        {"betas": ["x"]},
        {"anthropic_version": "2023-06-01"},
        # A native-only feature on a route only an OpenAI-compatible adapter serves.
        {"thinking": {"type": "enabled", "budget_tokens": 1024}},
    ],
)
async def test_an_unsupported_messages_capability_refuses_the_whole_batch(client, store, extra):
    body = _messages_batch(_messages(), _messages(**extra))

    response = await client.post("/v1/batches", json=body, headers=_versioned("2023-06-01"))

    assert response.status_code == 400
    assert "custom_id 'm-1'" in _message(response)
    assert store.created == []


async def test_a_messages_model_the_caller_may_not_use_reads_as_unknown(client, store):
    body = _messages_batch(_messages(ADMIN_MODEL))

    response = await client.post("/v1/batches", json=body, headers=_versioned("2023-06-01"))

    assert response.status_code == 400
    assert ADMIN_MODEL in _message(response) and "not found" in _message(response)
    assert store.created == []


async def test_messages_and_another_target_cannot_share_a_batch(client, store):
    body = {
        "requests": [
            _request("m", _messages(), url="/v1/messages"),
            _request("c", _chat(), url="/v1/chat/completions"),
        ]
    }

    response = await client.post("/v1/batches", json=body, headers=_versioned("2023-06-01"))

    assert response.status_code == 400
    assert "same url" in _message(response)


def _digest_of(store: FakeBatchStore) -> str:
    return store.options["idempotency"]["digest"]


async def test_the_version_is_part_of_the_idempotency_digest(client, store):
    headers = {**_auth(), "Idempotency-Key": "k"}
    for version in ("2023-06-01", "2026-10-21"):
        response = await client.post(
            "/v1/batches",
            json=_messages_batch(),
            headers={**headers, "anthropic-version": version},
        )
        assert response.status_code == 200, response.text
    first, second = (entry for entry in store.created)
    assert first["items"] == second["items"]
    # Same requests, different version: different digests, so a replay of one
    # is never answered with the other.
    digests = [
        admission.request_digest(
            "openai_inline",
            requests=[
                {"custom_id": "m-0", "method": "POST", "url": "/v1/messages", "body": _messages()}
            ],
            metadata=None,
            anthropic_version=version,
        )
        for version in ("2023-06-01", "2026-10-21")
    ]
    assert digests[0] != digests[1]
    assert _digest_of(store) == digests[1]


async def test_a_non_messages_digest_is_unchanged_by_versions(client, store):
    """Records written before versions existed must still replay after the upgrade."""
    await client.post("/v1/batches", json=_body(), headers={**_auth(), "Idempotency-Key": "k"})

    request = {
        "custom_id": "req-0",
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": _chat(),
    }
    before = json.dumps(
        {"surface": "openai_inline", "requests": [request], "metadata": None},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    assert _digest_of(store) == hashlib.sha256(before.encode()).hexdigest()


def _legacy_message_batch(store: FakeBatchStore, owner: str = "alice") -> str:
    """A batch the retired Message Batches API stored, as it sits in the database."""
    batch_id = "msgbatch_legacy0001"
    created = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
    store.batches[batch_id] = {
        "id": batch_id,
        "user_id": owner,
        "key_hash": f"hash-{owner}",
        "endpoint": "/v1/messages",
        "status": "completed",
        "model_ids": [MODEL],
        "request_count": 3,
        "completed_count": 2,
        "failed_count": 1,
        "metadata": None,
        "error": None,
        "cost_usd": 0.25,
        "created_at": created,
        "in_progress_at": created,
        "completed_at": created + timedelta(minutes=3),
        "failed_at": None,
        "expired_at": None,
        "cancelling_at": None,
        "cancelled_at": None,
        "expires_at": created + timedelta(hours=24),
        "paused_until": None,
        "api_surface": "anthropic",
        "target": "messages",
        "schema_version": 2,
        "phase": "sealed",
        "protocol_profile": "2023-06-01",
    }
    store.items[batch_id] = []
    return batch_id


async def test_a_legacy_message_batch_is_read_listed_and_deleted_through_v1_batches(client, store):
    batch_id = _legacy_message_batch(store)

    got = (await client.get(f"/v1/batches/{batch_id}", headers=_auth())).json()
    listed = (await client.get("/v1/batches", headers=_auth())).json()["data"]
    other = await client.get(f"/v1/batches/{batch_id}", headers=_auth("key-bob"))

    assert got["object"] == "batch" and got["status"] == "completed"
    assert got["endpoint"] == "/v1/messages" and got["anthropic_version"] == "2023-06-01"
    assert got["request_counts"] == {"total": 3, "completed": 2, "failed": 1}
    assert [row["id"] for row in listed] == [batch_id]
    assert other.status_code == 404
    deleted = await client.delete(f"/v1/batches/{batch_id}", headers=_auth())
    assert deleted.json() == {"id": batch_id, "object": "batch.deleted", "deleted": True}


async def test_a_non_messages_batch_shows_no_version(client):
    batch = await _create(client)
    assert batch["anthropic_version"] is None


# --- ownership --------------------------------------------------------------------


async def test_another_users_batch_reads_as_unknown(client, store):
    batch = await _create(client, "key-alice")
    path = f"/v1/batches/{batch['id']}"

    responses = [
        await client.get(path, headers=_auth("key-bob")),
        await client.get(f"{path}/results", headers=_auth("key-bob")),
        await client.post(f"{path}/cancel", headers=_auth("key-bob")),
        await client.delete(path, headers=_auth("key-bob")),
    ]

    assert [r.status_code for r in responses] == [404, 404, 404, 404]
    assert store.batches[batch["id"]]["status"] == "validating"
    listed = await client.get("/v1/batches", headers=_auth("key-bob"))
    assert listed.json()["data"] == []


async def test_an_admin_may_read_cancel_and_delete_any_batch(client, store):
    batch = await _create(client, "key-alice")
    path = f"/v1/batches/{batch['id']}"

    read = await client.get(path, headers=_auth("key-root"))
    results = await client.get(f"{path}/results", headers=_auth("key-root"))
    cancelled = await client.post(f"{path}/cancel", headers=_auth("key-root"))
    listed = await client.get("/v1/batches", headers=_auth("key-root"))
    deleted = await client.delete(path, headers=_auth("key-root"))

    assert read.json()["id"] == batch["id"]
    assert len(results.json()["data"]) == 1
    assert cancelled.json()["status"] == "cancelled"
    # Listing shows the caller's own batches, an administrator's included.
    assert listed.json()["data"] == []
    assert deleted.status_code == 200
    assert batch["id"] not in store.batches


@pytest.fixture
def audits(monkeypatch) -> list[dict[str, Any]]:
    """The audit rows the batch and file routes write, one dict of arguments each."""
    rows: list[dict[str, Any]] = []

    async def record(_op_store: Any, **kwargs: Any) -> None:
        rows.append(kwargs)

    monkeypatch.setattr(files, "log_admin_action", record)
    return rows


async def _one_result_line(**_kwargs: Any):
    yield b'{"custom_id": "req-0"}\n'


async def test_an_admin_reaching_another_owners_batch_is_audited_against_the_owner(
    client, store, audits, monkeypatch
):
    monkeypatch.setattr(batches, "stream_lines", _one_result_line)
    batch = await _create(client, "key-alice")
    path = f"/v1/batches/{batch['id']}"
    root = _auth("key-root")

    assert (await client.get(path, headers=root)).status_code == 200
    results = await client.get(f"{path}/results", headers=root)
    assert (await client.post(f"{path}/cancel", headers=root)).status_code == 200
    store.batches[batch["id"]]["phase"] = "sealed"
    assert (await client.get(f"{path}/output.jsonl", headers=root)).status_code == 200
    assert (await client.delete(path, headers=root)).status_code == 200

    assert [row["action"] for row in audits] == [
        "batch.jobs.read",
        "batch.results.read",
        "batch.jobs.cancel",
        "batch.results.download",
        "batch.jobs.delete",
    ]
    for row in audits:
        assert (row["actor"].type, row["actor"].id) == ("admin", "root")
        assert (row["target"].type, row["target"].id) == ("user", "alice")
        assert row["details"]["batch_id"] == batch["id"]
        assert row["success"] is True
    # A cancel and a delete name the status they found the batch in.
    assert audits[2]["details"]["status"] == "validating"
    assert audits[4]["details"]["status"] == "cancelled"
    # A page of results names what it returned.
    (result,) = results.json()["data"]
    assert audits[1]["details"] == {
        "batch_id": batch["id"],
        "after": None,
        "first_id": result["id"],
        "last_id": result["id"],
        "results": 1,
        "api_key_id": None,
    }


async def test_reaching_ones_own_batch_is_not_audited(client, store, audits, monkeypatch):
    monkeypatch.setattr(batches, "stream_lines", _one_result_line)
    for key in ("key-alice", "key-root"):
        batch = await _create(client, key)
        path = f"/v1/batches/{batch['id']}"
        await client.get(path, headers=_auth(key))
        await client.get(f"{path}/results", headers=_auth(key))
        await client.post(f"{path}/cancel", headers=_auth(key))
        store.batches[batch["id"]]["phase"] = "sealed"
        assert (await client.get(f"{path}/output.jsonl", headers=_auth(key))).status_code == 200
        assert (await client.delete(path, headers=_auth(key))).status_code == 200

    assert audits == []


async def test_another_owners_results_are_not_returned_when_the_audit_fails(
    app, store, monkeypatch
):
    batch = await _create_with(app, "key-alice")

    async def unwritable(_op_store: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the audit log is unavailable")

    monkeypatch.setattr(files, "log_admin_action", unwritable)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get(f"/v1/batches/{batch['id']}/results", headers=_auth("key-root"))

    assert response.status_code == 500
    assert "req-0" not in response.text


@pytest.mark.parametrize("change", ["cancel", "delete"])
async def test_another_owners_batch_is_not_changed_when_the_audit_fails(
    app, store, monkeypatch, change
):
    batch = await _create_with(app, "key-alice")
    before = (dict(store.batches[batch["id"]]), [dict(item) for item in store.items[batch["id"]]])

    async def unwritable(_op_store: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the audit log is unavailable")

    monkeypatch.setattr(files, "log_admin_action", unwritable)
    path = f"/v1/batches/{batch['id']}"
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        if change == "cancel":
            response = await ac.post(f"{path}/cancel", headers=_auth("key-root"))
        else:
            response = await ac.delete(path, headers=_auth("key-root"))

    # Audited before it is made: a change whose row cannot be written is not made.
    assert response.status_code == 500
    assert (store.batches[batch["id"]], store.items[batch["id"]]) == before


async def test_a_delete_refused_after_its_audit_is_recorded_as_not_made(
    client, store, audits, monkeypatch
):
    batch = await _create(client, "key-alice")

    async def still_running(batch_id: str, *, user_id: str | None = None) -> bool:
        raise BatchDeleteInProgress(batch_id)

    monkeypatch.setattr(store, "delete_batch", still_running)
    response = await client.delete(f"/v1/batches/{batch['id']}", headers=_auth("key-root"))

    assert response.status_code == 409
    assert batch["id"] in store.batches
    assert [(row["action"], row["success"]) for row in audits] == [
        ("batch.jobs.delete", True),
        ("batch.jobs.delete", False),
    ]
    assert audits[1]["details"] == {
        "batch_id": batch["id"],
        "status": "validating",
        "error": "not made (HTTP 409)",
        "api_key_id": None,
    }


async def test_a_cancel_of_a_finished_batch_records_the_status_it_found(client, store, audits):
    batch = await _create(client, "key-alice")
    store.batches[batch["id"]]["status"] = "completed"

    response = await client.post(f"/v1/batches/{batch['id']}/cancel", headers=_auth("key-root"))

    # Returned unchanged; the row says the cancel found it already finished.
    assert response.json()["status"] == "completed"
    (row,) = audits
    assert (row["action"], row["details"]["status"]) == ("batch.jobs.cancel", "completed")


async def test_another_owners_batch_is_not_reached_without_an_audit_log(app, client, store):
    app.dependency_overrides[get_operational_store] = lambda: None
    batch = await _create(client, "key-alice")
    path = f"/v1/batches/{batch['id']}"

    read = await client.get(path, headers=_auth("key-root"))
    deleted = await client.delete(path, headers=_auth("key-root"))
    own = await client.get(path, headers=_auth("key-alice"))

    # Nowhere to write its row: neither answered nor deleted. One's own needs none.
    assert (read.status_code, deleted.status_code) == (500, 500)
    assert batch["id"] in store.batches
    assert own.status_code == 200


async def _create_with(app, key: str) -> dict[str, Any]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await _create(ac, key)


async def test_the_anonymous_caller_of_an_auth_disabled_gateway_reaches_only_its_own(
    client, users, store
):
    """Its admin role opens the API, not the batches stored under real accounts."""
    users["anon"] = {"user_id": "anonymous", "role": "admin", "authenticated": False}
    theirs = await _create(client, "key-alice")
    own = await _create(client, "anon")
    path = f"/v1/batches/{theirs['id']}"

    responses = [
        await client.get(path, headers=_auth("anon")),
        await client.get(f"{path}/results", headers=_auth("anon")),
        await client.get(f"{path}/output.jsonl", headers=_auth("anon")),
        await client.post(f"{path}/cancel", headers=_auth("anon")),
        await client.delete(path, headers=_auth("anon")),
    ]

    assert [r.status_code for r in responses] == [404] * 5
    assert store.batches[theirs["id"]]["status"] == "validating"
    read = await client.get(f"/v1/batches/{own['id']}", headers=_auth("anon"))
    assert read.json()["id"] == own["id"]


async def test_an_unknown_batch_is_404(client):
    response = await client.get("/v1/batches/batch_missing", headers=_auth())

    assert response.status_code == 404
    assert _message(response) == "Batch 'batch_missing' not found"


# --- paging -----------------------------------------------------------------------


async def test_results_page_in_submission_order(client, store):
    batch = await _create(client, body=_body(5))

    first = await client.get(f"/v1/batches/{batch['id']}/results?limit=2", headers=_auth())
    page = first.json()
    second = await client.get(
        f"/v1/batches/{batch['id']}/results?limit=2&after={page['last_id']}", headers=_auth()
    )
    third = await client.get(
        f"/v1/batches/{batch['id']}/results?limit=2&after={second.json()['last_id']}",
        headers=_auth(),
    )

    assert page["object"] == "list"
    assert [r["id"] for r in page["data"]] == ["batch_req_1", "batch_req_2"]
    assert [r["custom_id"] for r in page["data"]] == ["req-0", "req-1"]
    assert (page["first_id"], page["last_id"], page["has_more"]) == (
        "batch_req_1",
        "batch_req_2",
        True,
    )
    assert [r["custom_id"] for r in second.json()["data"]] == ["req-2", "req-3"]
    assert second.json()["has_more"] is True
    assert [r["custom_id"] for r in third.json()["data"]] == ["req-4"]
    assert third.json()["has_more"] is False


async def test_results_carry_each_requests_outcome(client, store):
    batch = await _create(client, body=_body(3))
    done, failed, _queued = store.items[batch["id"]]
    done.update(
        status="completed",
        status_code=200,
        request_id="req_abc",
        response={"id": "chatcmpl-1", "object": "chat.completion", "choices": []},
    )
    failed.update(
        status="failed",
        status_code=400,
        error={"code": "invalid_request", "message": "bad", "status": 400},
    )

    response = await client.get(f"/v1/batches/{batch['id']}/results", headers=_auth())

    first, second, third = response.json()["data"]
    assert first == {
        "id": "batch_req_1",
        "custom_id": "req-0",
        "status": "completed",
        "response": {
            "status_code": 200,
            "request_id": "req_abc",
            "body": {"id": "chatcmpl-1", "object": "chat.completion", "choices": []},
        },
        "error": None,
    }
    assert second["status"] == "failed"
    assert second["response"] is None
    assert second["error"] == {"code": "invalid_request", "message": "bad", "status": 400}
    assert (third["status"], third["response"], third["error"]) == ("queued", None, None)


async def test_a_page_of_results_stops_at_its_size_budget(client, store, monkeypatch):
    """Large results come a few to a page, each page still saying more follow."""
    monkeypatch.setattr(batches, "RESULTS_PAGE_BYTES", 2500)
    batch = await _create(client, body=_body(5))
    for item in store.items[batch["id"]]:
        item.update(
            status="completed",
            status_code=200,
            response={"object": "list", "data": [{"embedding": [0.5] * 200}]},
        )

    seen: list[str] = []
    after = None
    pages = 0
    while True:
        params = {"limit": 1000, **({"after": after} if after else {})}
        page = (
            await client.get(f"/v1/batches/{batch['id']}/results", params=params, headers=_auth())
        ).json()
        pages += 1
        seen += [r["custom_id"] for r in page["data"]]
        assert len(page["data"]) <= 2
        if not page["has_more"]:
            break
        after = page["last_id"]

    assert seen == [f"req-{i}" for i in range(5)]
    assert pages == 3


async def test_a_result_larger_than_the_budget_still_comes_alone(client, store, monkeypatch):
    monkeypatch.setattr(batches, "RESULTS_PAGE_BYTES", 10)
    batch = await _create(client, body=_body(2))
    for item in store.items[batch["id"]]:
        item.update(status="completed", status_code=200, response={"text": "x" * 100})

    page = (await client.get(f"/v1/batches/{batch['id']}/results", headers=_auth())).json()

    assert [r["custom_id"] for r in page["data"]] == ["req-0"]
    assert page["data"][0]["response"]["body"] == {"text": "x" * 100}
    assert page["has_more"] is True


@pytest.mark.parametrize("after", ["12", "req_12", "batch_req_x", "batch_req_" + "9" * 19])
async def test_a_malformed_results_cursor_is_400(client, after):
    batch = await _create(client)

    response = await client.get(
        f"/v1/batches/{batch['id']}/results", params={"after": after}, headers=_auth()
    )

    assert response.status_code == 400
    assert "batch_req_" in _message(response)


@pytest.mark.parametrize("limit", [0, 1001])
async def test_results_limit_is_bounded(client, limit):
    batch = await _create(client)

    response = await client.get(
        f"/v1/batches/{batch['id']}/results", params={"limit": limit}, headers=_auth()
    )

    assert response.status_code == 422


async def test_batches_list_newest_first_a_page_at_a_time(client):
    ids = [(await _create(client))["id"] for _ in range(3)]

    first = await client.get("/v1/batches?limit=2", headers=_auth())
    second = await client.get(
        f"/v1/batches?limit=2&after={first.json()['last_id']}", headers=_auth()
    )

    assert first.json()["object"] == "list"
    assert [b["id"] for b in first.json()["data"]] == [ids[2], ids[1]]
    assert first.json()["has_more"] is True
    assert (first.json()["first_id"], first.json()["last_id"]) == (ids[2], ids[1])
    assert [b["id"] for b in second.json()["data"]] == [ids[0]]
    assert second.json()["has_more"] is False


@pytest.mark.parametrize("limit", [0, 101])
async def test_list_limit_is_bounded(client, limit):
    response = await client.get("/v1/batches", params={"limit": limit}, headers=_auth())

    assert response.status_code == 422


async def test_an_empty_list(client):
    response = await client.get("/v1/batches", headers=_auth())

    assert response.json() == {
        "object": "list",
        "data": [],
        "has_more": False,
        "first_id": None,
        "last_id": None,
    }


# --- cancel and delete ----------------------------------------------------------------


async def test_cancel_stops_queued_requests(client, store):
    batch = await _create(client, body=_body(2))

    response = await client.post(f"/v1/batches/{batch['id']}/cancel", headers=_auth())

    cancelled = response.json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancelling_at"] is not None
    assert cancelled["cancelled_at"] is not None
    assert [i["status"] for i in store.items[batch["id"]]] == ["cancelled", "cancelled"]


async def test_cancel_waits_for_running_requests(client, store):
    batch = await _create(client, body=_body(2))
    store.items[batch["id"]][0]["status"] = "running"

    response = await client.post(f"/v1/batches/{batch['id']}/cancel", headers=_auth())

    assert response.json()["status"] == "cancelling"
    assert response.json()["cancelled_at"] is None


async def test_cancelling_a_finished_batch_returns_it_unchanged(client, store):
    batch = await _create(client)
    store.batches[batch["id"]]["status"] = "completed"

    response = await client.post(f"/v1/batches/{batch['id']}/cancel", headers=_auth())

    assert response.status_code == 200
    assert response.json()["status"] == "completed"


async def test_delete_removes_the_batch(client, store):
    batch = await _create(client)
    path = f"/v1/batches/{batch['id']}"

    deleted = await client.delete(path, headers=_auth())
    again = await client.delete(path, headers=_auth())

    assert deleted.json() == {"id": batch["id"], "object": "batch.deleted", "deleted": True}
    assert batch["id"] not in store.batches
    assert again.status_code == 404
    assert (await client.get(path, headers=_auth())).status_code == 404


async def test_delete_is_409_while_an_upstream_request_lease_is_live(client, store, monkeypatch):
    batch = await _create(client)
    path = f"/v1/batches/{batch['id']}"

    async def delete_in_progress(batch_id, *, user_id=None, **scope):
        raise BatchDeleteInProgress(batch_id)

    monkeypatch.setattr(store, "delete_batch", delete_in_progress)

    response = await client.delete(path, headers=_auth())

    assert response.status_code == 409
    assert _message(response) == (
        f"Batch '{batch['id']}' has a running request; cancel the batch and wait for its "
        "running requests to finish before deleting it"
    )
    assert batch["id"] in store.batches


@pytest.mark.parametrize("number", ["1e999", "-1e999"])
async def test_overflowing_json_number_is_refused_before_storage(client, store, number):
    raw = json.dumps(_body()).replace('"hello"', '{"nested": [' + number + "]}")
    response = await client.post("/v1/batches", content=raw, headers=_auth())
    assert response.status_code == 400, response.text
    assert not store.created


@pytest.mark.parametrize(
    "extra", [{"temperature": 3}, {"top_p": 2}, {"max_output_tokens": 0}, {"seed": []}]
)
async def test_invalid_responses_parameters_refuse_entire_batch(client, store, extra):
    body = {"model": MODEL, "input": "hello", **extra}
    response = await client.post(
        "/v1/batches",
        json={"requests": [_request("bad", body, url="/v1/responses")]},
        headers=_auth(),
    )
    assert response.status_code == 400, response.text
    assert not store.created


@pytest.mark.parametrize("target", ["chat", "messages", "responses"])
async def test_admission_checks_online_element_limits(client, store, monkeypatch, target):
    from serving.protocols import request_limits

    monkeypatch.setattr(request_limits, "MAX_MESSAGES", 1)
    if target == "responses":
        body = {"model": MODEL, "input": ["one", "two"]}
        url, headers = "/v1/responses", _auth()
    else:
        body = _chat()
        body["messages"] *= 2
        if target == "messages":
            body["max_tokens"] = 16
        url = "/v1/messages" if target == "messages" else "/v1/chat/completions"
        headers = _versioned("2023-06-01") if target == "messages" else _auth()
    response = await client.post(
        "/v1/batches", json={"requests": [_request("bad", body, url=url)]}, headers=headers
    )
    assert response.status_code == 400, response.text
    assert "Too many" in _message(response)
    assert not store.created


@pytest.mark.parametrize("case", ["instructions", "stop"])
async def test_responses_admission_checks_translated_chat_limits(client, store, monkeypatch, case):
    from serving.protocols import request_limits

    body = {"model": MODEL, "input": "hello"}
    if case == "instructions":
        monkeypatch.setattr(request_limits, "MAX_MESSAGES", 1)
        body["instructions"] = "be brief"
    else:
        monkeypatch.setattr(request_limits, "MAX_STOP_SEQUENCES", 1)
        body["stop"] = ["one", "two"]
    response = await client.post(
        "/v1/batches",
        json={"requests": [_request("bad", body, url="/v1/responses")]},
        headers=_auth(),
    )
    assert response.status_code == 400, response.text
    assert "Too many" in _message(response)
    assert not store.created


# --- retry failed ---------------------------------------------------------------


def _fail(item: dict[str, Any], code: str = "timeout", status: int = 504) -> None:
    item.update(
        status="failed",
        status_code=status,
        error={"code": code, "message": "no", "status": status},
    )


def _finish(store: FakeBatchStore, batch: dict[str, Any], status: str = "completed") -> None:
    """Leave *batch* as its last request's end does: its status final, its results sealed."""
    store.batches[batch["id"]].update(status=status, phase="sealed")


async def test_retry_creates_a_batch_of_only_the_retryable_failures(client, store, scheduler):
    batch = await _create(client, body=_body(3))
    completed, timed_out, invalid = store.items[batch["id"]]
    completed.update(status="completed", status_code=200, response={"id": "c"})
    _fail(timed_out, "timeout", 504)
    _fail(invalid, "invalid_request", 400)
    _finish(store, batch)
    notified = scheduler.notified

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["object"] == "batch.retry_failed"
    assert answer["source_batch_id"] == batch["id"]
    assert answer["retried"] == 1
    assert answer["skipped"] == 1
    new_id = answer["id"]
    assert new_id != batch["id"]
    assert [i["custom_id"] for i in store.items[new_id]] == ["req-1"]
    assert store.items[new_id][0]["request"] == store.items[batch["id"]][1]["request"]
    assert store.batches[new_id]["status"] == "validating"
    assert store.batches[new_id]["metadata"] == {"retried_from": batch["id"]}
    assert store.batches[new_id]["key_hash"] == "hash-alice"
    assert store.batches[new_id]["api_surface"] == "openai_inline"
    assert scheduler.notified == notified + 1
    assert [i["status"] for i in store.items[batch["id"]]] == ["completed", "failed", "failed"]
    assert store.batches[batch["id"]]["status"] == "completed"


async def test_retry_keeps_source_metadata_and_target(client, store, services):
    services.embedding_adapters = {MODEL: _adapter(MODEL)}
    batch = await _create(client, body=_body(1, metadata={"run": "eval-1"}))
    source = store.batches[batch["id"]]
    source.update(
        status="failed",
        phase="sealed",
        target="embeddings",
        endpoint="/v1/embeddings",
        api_surface="openai_file",
        protocol_profile=None,
    )
    store.items[batch["id"]][0]["request"] = {"model": MODEL, "input": "hello"}
    _fail(store.items[batch["id"]][0], "upstream_error", 502)

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    new_id = response.json()["id"]
    new = store.batches[new_id]
    assert new["metadata"] == {"run": "eval-1", "retried_from": batch["id"]}
    assert (new["endpoint"], new["target"]) == ("/v1/embeddings", "embeddings")
    assert new["api_surface"] == "openai_inline"


@pytest.mark.parametrize(
    "code,status",
    [
        ("timeout", 504),
        ("upstream_error", 502),
        ("service_unavailable", 503),
        ("rate_limited", 429),
        # Still waiting for capacity upstream when the window closed.
        ("model_queued", 503),
    ],
)
async def test_every_transient_failure_is_retryable(client, store, code, status):
    batch = await _create(client)
    _fail(store.items[batch["id"]][0], code, status)
    _finish(store, batch)

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    assert response.status_code == 200
    assert response.json()["retried"] == 1


@pytest.mark.parametrize("code,status", [("invalid_request", 400), ("forbidden", 403)])
async def test_a_permanent_failure_is_not_retried(client, store, code, status):
    batch = await _create(client)
    _fail(store.items[batch["id"]][0], code, status)
    _finish(store, batch)

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    assert response.status_code == 409
    assert "no failed requests that may pass" in _message(response)
    assert len(store.batches) == 1


@pytest.mark.parametrize("status", sorted(TERMINAL_BATCH_STATUSES))
async def test_any_finished_batch_can_be_retried(client, store, status):
    batch = await _create(client)
    _fail(store.items[batch["id"]][0])
    _finish(store, batch, status)

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    assert response.status_code == 200


async def test_an_unfinished_batch_is_409(client, store):
    batch = await _create(client)
    _fail(store.items[batch["id"]][0])

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    assert response.status_code == 409
    assert "only a finished batch can be retried" in _message(response)


async def test_retrying_an_unknown_batch_is_404(client):
    response = await client.post("/v1/batches/batch_x/retry-failed", headers=_auth())

    assert response.status_code == 404


async def test_another_users_batch_cannot_be_retried(client, store):
    batch = await _create(client, key="key-alice")
    _fail(store.items[batch["id"]][0])
    _finish(store, batch)

    for key in ("key-bob", "key-root"):
        response = await client.post(f"/v1/batches/{batch['id']}/retry-failed", headers=_auth(key))
        assert response.status_code == 404

    assert len(store.batches) == 1


async def test_retrying_needs_the_create_role(client, store):
    batch = await _create(client, key="key-alice")
    _fail(store.items[batch["id"]][0])
    _finish(store, batch)
    store.batches[batch["id"]]["user_id"] = "carol"

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-carol")
    )

    assert response.status_code == 403
    assert len(store.batches) == 1


async def test_retrying_on_behalf_of_another_is_400(client, store):
    batch = await _create(client)
    _fail(store.items[batch["id"]][0])
    _finish(store, batch)

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed",
        headers={**_auth("key-alice"), "X-On-Behalf-Of": "bob"},
    )

    assert response.status_code == 400
    assert len(store.batches) == 1


async def test_retry_is_repeatable_while_the_source_exists(client, store):
    batch = await _create(client)
    _fail(store.items[batch["id"]][0])
    _finish(store, batch)
    path = f"/v1/batches/{batch['id']}/retry-failed"

    first = await client.post(path, headers=_auth("key-alice"))
    second = await client.post(path, headers=_auth("key-alice"))

    assert first.status_code == second.status_code == 200
    assert first.json()["id"] != second.json()["id"]
    assert store.batches[batch["id"]]["status"] == "completed"


async def test_a_batch_still_finishing_a_request_after_it_expired_is_not_retried_yet(client, store):
    # Its window closed while a request ran: the batch is not finished until
    # that one is, and a retry now would leave out whatever it ends with.
    batch = await _create(client, body=_body(2))
    _fail(store.items[batch["id"]][0])
    store.items[batch["id"]][1]["status"] = "running"
    store.batches[batch["id"]]["status"] = "expired"

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    assert response.status_code == 409, response.text
    assert "is in_progress" in _message(response)
    assert len(store.batches) == 1


async def test_a_retry_checks_each_request_as_a_create_does(client, store, users):
    # Retried, the request fails like a create with it: here the caller lost the
    # role the model needs, so it would only fail when it ran.
    batch = await _create(
        client, key="key-root", body={"requests": [_request("only", _chat(ADMIN_MODEL))]}
    )
    _fail(store.items[batch["id"]][0])
    _finish(store, batch)
    users["key-root"]["role"] = "internal"

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-root")
    )

    assert response.status_code in (400, 404), response.text
    assert "custom_id 'only'" in _message(response)
    assert len(store.batches) == 1


async def test_a_retry_holds_no_more_requests_than_a_create_may(client, store, settings):
    batch = await _create(client, body=_body(3))
    for item in store.items[batch["id"]]:
        _fail(item)
    _finish(store, batch)
    settings["BATCH_MAX_REQUESTS"] = "2"

    response = await client.post(
        f"/v1/batches/{batch['id']}/retry-failed", headers=_auth("key-alice")
    )

    assert response.status_code == 400, response.text
    assert "at most 2 requests" in _message(response)
    assert len(store.batches) == 1


async def test_an_inline_batch_is_in_progress_until_its_running_requests_finish(client, store):
    # Expired with a request running: that request still finishes and counts,
    # so the batch shows in_progress until it has, as a file batch does.
    batch = await _create(client, body=_body(2))
    store.items[batch["id"]][1]["status"] = "running"
    store.batches[batch["id"]].update(status="expired", expired_at=datetime.now(UTC))

    shown = (await client.get(f"/v1/batches/{batch['id']}", headers=_auth())).json()
    assert (shown["status"], shown["expired_at"]) == ("in_progress", None)

    _finish(store, batch, "expired")
    shown = (await client.get(f"/v1/batches/{batch['id']}", headers=_auth())).json()
    assert shown["status"] == "expired"
    assert shown["expired_at"] is not None
