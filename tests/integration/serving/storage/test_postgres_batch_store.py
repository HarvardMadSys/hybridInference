"""The batch store against Postgres.

The API, worker and admin tests use stand-ins, so this is where the SQL runs. It
carries the promises the rest of batch inference relies on: a model's cap holds
across every claimer at once, models never wait on each other, batches take
turns, a dead worker's item comes back, a worker's write applies only under its
own claim, a cancel is never lost, and expiry, finalization, retention and both
deletes remove what they should and nothing else.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

from serving.batch.renderers import result_line
from serving.storage import batch_store
from serving.storage.batch_store import (
    PAUSE_ORGANIZATION_SUSPENDED,
    TERMINAL_BATCH_STATUSES,
    BatchDeleteInProgress,
    BatchLimitExceeded,
    BatchOwnerUnavailable,
    BatchStore,
)
from serving.storage.pools import SingleConnectionPool
from tests.fixtures import batch_results, batch_rows, postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

ENDPOINT = "/v1/chat/completions"
BATCH_KEYS = {
    "id",
    "user_id",
    "key_hash",
    "endpoint",
    "status",
    "model_ids",
    "request_count",
    "completed_count",
    "failed_count",
    "metadata",
    "error",
    "cost_usd",
    "created_at",
    "in_progress_at",
    "completed_at",
    "failed_at",
    "expired_at",
    "cancelling_at",
    "cancelled_at",
    "expires_at",
    "paused_until",
    # Added with API surfaces, targets, phases, files and attempt accounting.
    "api_surface",
    "target",
    "schema_version",
    "protocol_profile",
    "phase",
    "pending_terminal_status",
    "validation_error",
    "input_file_id",
    "output_file_id",
    "error_file_id",
    "results_expires_at",
    "finalizing_at",
    "sealed_at",
    "cancelled_count",
    "expired_count",
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "unknown_cost_count",
    "idempotency_key",
    # Added with batches created in the console, and pause reasons.
    "display_name",
    "description",
    "created_via",
    "console_spec",
    "paused_reason",
}
RATE_LIMITED = {"code": "rate_limited", "message": "slow down", "status": 429}
_TEST_USERS = ("alice", "bob", "carol", "dave", "erin")


async def _wipe(pool: Any) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM batch_jobs")
        await conn.execute("DELETE FROM batch_model_limits")


async def _reset_test_users(pool: Any, *, create: bool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id = ANY($1::text[])", list(_TEST_USERS))
        if create:
            await conn.executemany(
                "INSERT INTO users (id, email, password_hash, status) "
                "VALUES ($1, $2, 'x', 'active')",
                [(user, f"batch-store-{user}@example.invalid") for user in _TEST_USERS],
            )


@pytest_asyncio.fixture
async def pool():
    pool = await postgres.create_pool(min_size=1, max_size=6)
    # Claims, sweeps and model stats read every batch in the database, so each
    # test starts from none (no other test file writes these tables).
    await _wipe(pool)
    await _reset_test_users(pool, create=True)
    try:
        yield pool
    finally:
        await _wipe(pool)
        await _reset_test_users(pool, create=False)
        await pool.close()


@pytest.fixture
def store(pool):
    return BatchStore(pool)


def _model() -> str:
    return f"model-{uuid.uuid4().hex[:8]}"


def _items(model: str, count: int, *, prefix: str = "req") -> list[dict[str, Any]]:
    return [
        {
            "custom_id": f"{prefix}-{i}",
            "model_id": model,
            "request": {"model": model, "messages": [{"role": "user", "content": f"q{i} ✓"}]},
        }
        for i in range(count)
    ]


async def _create(
    store: BatchStore,
    items: list[dict[str, Any]],
    *,
    user: str = "alice",
    window: int | None = 3600,
    metadata: dict[str, Any] | None = None,
    key_hash: str | None = "key-hash",
    model_ids: list[str] | None = None,
) -> dict[str, Any]:
    return await store.create_batch(
        batch_id=f"batch_{uuid.uuid4().hex}",
        user_id=user,
        key_hash=key_hash,
        endpoint=ENDPOINT,
        model_ids=sorted({i["model_id"] for i in items}) if model_ids is None else model_ids,
        items=items,
        metadata=metadata,
        completion_window_seconds=window,
    )


async def _claim(
    store: BatchStore,
    model: str,
    *,
    worker: str = "worker-1",
    limit: int = 10,
    max_running: int = 100,
    lease: int = 300,
) -> list[dict[str, Any]]:
    return await store.claim_items(
        model_id=model,
        worker_id=worker,
        limit=limit,
        max_running=max_running,
        lease_seconds=lease,
    )


async def _complete(
    store: BatchStore,
    item: dict[str, Any],
    *,
    worker: str = "worker-1",
    attempt: int | None = None,
    error: dict[str, Any] | None = None,
    cost: float | None = None,
    cached: int | None = None,
) -> bool:
    return await store.complete_item(
        item_id=item["id"],
        worker_id=worker,
        # The claim's fencing token (attempt_seq), not the retry count.
        attempt=item["attempt_seq"] if attempt is None else attempt,
        response=None if error else {"id": f"chatcmpl-{item['id']}", "choices": []},
        error=error,
        status_code=error.get("status", 500) if error else 200,
        prompt_tokens=None if error else 10,
        completion_tokens=None if error else 5,
        cost_usd=cost,
        request_id=f"req-{item['id']}",
        cached_tokens=cached,
    )


async def _retry(store: BatchStore, item: dict[str, Any], *, when: datetime | None = None) -> bool:
    return await store.retry_item(
        item_id=item["id"],
        worker_id="worker-1",
        attempt=item["attempt_seq"],
        next_attempt_at=when or datetime.now(UTC) - timedelta(seconds=1),
        error=RATE_LIMITED,
    )


async def _execute(pool: Any, sql: str, *args: Any) -> None:
    async with pool.acquire() as conn:
        await conn.execute(sql, *args)


async def _rows(pool: Any, batch_id: str) -> list[dict[str, Any]]:
    """The batch's items as stored, in id order, JSON columns still encoded."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, custom_id, status, attempts, claimed_by, started_at, lease_expires_at, "
            "next_attempt_at, error FROM batch_items WHERE batch_id = $1 ORDER BY id",
            batch_id,
        )
    return [dict(row) for row in rows]


async def _statuses(pool: Any, batch_id: str) -> list[str]:
    return [row["status"] for row in await _rows(pool, batch_id)]


async def _expire_lease(pool: Any, item_id: int) -> None:
    await _execute(
        pool,
        "UPDATE batch_items SET lease_expires_at = now() - interval '1 second' WHERE id = $1",
        item_id,
    )


class _PauseAfterStatementConnection:
    """Pause after one matching SQL statement while its transaction stays open."""

    def __init__(
        self,
        conn: Any,
        needle: str,
        reached: asyncio.Event,
        resume: asyncio.Event,
        started: asyncio.Event | None = None,
    ) -> None:
        self._conn = conn
        self._needle = needle
        self._reached = reached
        self._resume = resume
        self._started = started
        self._paused = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def _signal_before_match(self, query: str) -> None:
        if not self._paused and self._needle in query and self._started is not None:
            self._started.set()

    async def _pause_after_match(self, query: str) -> None:
        if not self._paused and self._needle in query:
            self._paused = True
            self._reached.set()
            await self._resume.wait()

    async def fetchval(self, query: str, *args: Any) -> Any:
        self._signal_before_match(query)
        result = await self._conn.fetchval(query, *args)
        await self._pause_after_match(query)
        return result

    async def execute(self, query: str, *args: Any) -> Any:
        self._signal_before_match(query)
        result = await self._conn.execute(query, *args)
        await self._pause_after_match(query)
        return result


class _PauseAfterStatementAcquire:
    def __init__(
        self,
        pool: Any,
        needle: str,
        reached: asyncio.Event,
        resume: asyncio.Event,
        started: asyncio.Event | None = None,
    ) -> None:
        self._acquire = pool.acquire()
        self._needle = needle
        self._reached = reached
        self._resume = resume
        self._started = started

    async def __aenter__(self) -> _PauseAfterStatementConnection:
        conn = await self._acquire.__aenter__()
        return _PauseAfterStatementConnection(
            conn,
            self._needle,
            self._reached,
            self._resume,
            self._started,
        )

    async def __aexit__(self, *args: Any) -> Any:
        return await self._acquire.__aexit__(*args)


class _PauseAfterStatementPool:
    def __init__(
        self,
        pool: Any,
        needle: str,
        reached: asyncio.Event,
        resume: asyncio.Event,
        started: asyncio.Event | None = None,
    ) -> None:
        self._pool = pool
        self._needle = needle
        self._reached = reached
        self._resume = resume
        self._started = started

    def acquire(self) -> _PauseAfterStatementAcquire:
        return _PauseAfterStatementAcquire(
            self._pool,
            self._needle,
            self._reached,
            self._resume,
            self._started,
        )


# -- API surface ---------------------------------------------------------------


async def test_a_created_batch_reads_back_as_created(store):
    model = _model()
    created = await _create(store, _items(model, 3), metadata={"project": "eval ✓"}, window=7200)

    assert set(created) == BATCH_KEYS
    assert created["status"] == "validating"
    assert created["user_id"] == "alice"
    assert created["key_hash"] == "key-hash"
    assert created["endpoint"] == ENDPOINT
    assert created["model_ids"] == [model]
    assert created["request_count"] == 3
    assert (created["completed_count"], created["failed_count"]) == (0, 0)
    assert created["metadata"] == {"project": "eval ✓"}
    assert created["error"] is None
    assert created["cost_usd"] == 0.0
    assert isinstance(created["cost_usd"], float)
    assert created["created_at"].tzinfo is not None
    assert created["expires_at"] - created["created_at"] == timedelta(hours=2)
    for key in ("in_progress_at", "completed_at", "failed_at", "expired_at", "paused_until"):
        assert created[key] is None
    assert await store.get_batch(created["id"]) == created


async def test_reads_are_scoped_to_the_owner_when_asked(store):
    created = await _create(store, _items(_model(), 1))

    assert await store.get_batch(created["id"], user_id="bob") is None
    assert (await store.get_batch(created["id"], user_id="alice"))["id"] == created["id"]
    assert await store.get_batch("batch_unknown") is None


async def test_a_users_batches_list_newest_first_in_pages(store):
    model = _model()
    mine = [(await _create(store, _items(model, 1)))["id"] for _ in range(5)]
    theirs = (await _create(store, _items(model, 1), user="bob"))["id"]
    newest_first = list(reversed(mine))

    first = await store.list_batches(user_id="alice", limit=2)
    second = await store.list_batches(user_id="alice", limit=2, after=first[-1]["id"])
    third = await store.list_batches(user_id="alice", limit=2, after=second[-1]["id"])

    assert [b["id"] for b in first + second + third] == newest_first
    assert await store.list_batches(user_id="alice", limit=2, after=third[-1]["id"]) == []
    # A cursor that names no batch of this user ends the listing.
    assert await store.list_batches(user_id="alice", limit=2, after="batch_unknown") == []
    assert await store.list_batches(user_id="alice", limit=2, after=theirs) == []
    assert [b["id"] for b in await store.list_batches(user_id="bob", limit=10)] == [theirs]


async def test_a_result_page_is_cut_by_the_size_of_its_items(store):
    """Pages by bytes as well as by count, the first item always, the rest as they fit."""
    model = _model()
    created = await _create(store, _items(model, 6))
    claimed = await _claim(store, model, limit=6)
    big = {"object": "list", "data": [{"embedding": [0.123456789] * 3000}]}
    # The last carries a NUL, so it is stored in the envelope JSONB cannot avoid.
    small = {"small": "a\x00b"}
    for item in claimed:
        assert await store.complete_item(
            item_id=item["id"],
            worker_id="worker-1",
            attempt=item["attempt_seq"],
            response=big if item["custom_id"] != "req-5" else small,
            error=None,
            status_code=200,
        )
    batch_id = created["id"]
    size = len(json.dumps(big))

    # Two of these fit in a budget of two and a half; the page says more follow.
    page, more = await store.result_page(batch_id, max_bytes=int(size * 2.5))
    assert [r["custom_id"] for r in page] == ["req-0", "req-1"]
    assert more is True
    assert all(r["bytes"] > size * 0.5 for r in page)
    # The response is left as text, and decodes to what was stored.
    assert "response" not in page[0]
    assert batch_store.load_response(page[0])["response"] == big
    # One larger than the whole budget still comes, alone.
    page, more = await store.result_page(batch_id, max_bytes=10, after=page[-1]["id"])
    assert [r["custom_id"] for r in page] == ["req-2"]
    assert more is True
    # The count still bounds a page; the last page says nothing follows.
    page, more = await store.result_page(batch_id, max_bytes=10**9, after=page[-1]["id"], limit=2)
    assert [r["custom_id"] for r in page] == ["req-3", "req-4"]
    assert more is True
    page, more = await store.result_page(batch_id, max_bytes=10**9, after=page[-1]["id"])
    assert [r["custom_id"] for r in page] == ["req-5"]
    assert more is False
    assert batch_store.load_response(page[0])["response"] == small
    assert await store.result_page(batch_id, max_bytes=10**9, after=page[-1]["id"]) == ([], False)
    # Only the statuses asked for.
    assert await store.result_page(batch_id, max_bytes=10**9, statuses=frozenset({"failed"})) == (
        [],
        False,
    )


async def test_a_request_page_is_cut_by_the_size_of_its_requests(store):
    model = _model()
    items = _items(model, 3)
    items[0]["request"]["messages"][0]["content"] = "x" * 50_000
    created = await _create(store, items)

    page, more = await store.request_page(created["id"], max_bytes=20_000)
    assert [r["custom_id"] for r in page] == ["req-0"]
    assert more is True
    assert batch_store.load_request(page[0])["request"] == items[0]["request"]
    page, more = await store.request_page(created["id"], max_bytes=20_000, after=page[0]["id"])
    assert [r["custom_id"] for r in page] == ["req-1", "req-2"]
    assert more is False


async def test_unstorable_custom_ids_are_refused_and_nothing_is_stored(store):
    model = _model()
    duplicated = [*_items(model, 2), _items(model, 1)[0]]  # req-0 twice
    with_nul = [{"custom_id": "a\x00b", "model_id": model, "request": {}}]

    with pytest.raises(ValueError, match="'req-0' appears more than once"):
        await _create(store, duplicated)
    with pytest.raises(ValueError, match="NUL"):
        await _create(store, with_nul)

    assert await store.list_batches(user_id="alice", limit=10) == []


async def test_authenticated_create_requires_a_locked_active_owner(pool, store):
    model = _model()

    await _execute(pool, "UPDATE users SET status = 'suspended' WHERE id = 'alice'")
    with pytest.raises(BatchOwnerUnavailable):
        await _create(store, _items(model, 1))

    await _execute(
        pool,
        "UPDATE users SET status = 'active', hard_delete_pending = TRUE WHERE id = 'alice'",
    )
    with pytest.raises(BatchOwnerUnavailable):
        await _create(store, _items(model, 1))

    await _execute(pool, "DELETE FROM users WHERE id = 'alice'")
    with pytest.raises(BatchOwnerUnavailable):
        await _create(store, _items(model, 1))

    assert await store.list_batches(user_id="alice", limit=10) == []


async def test_auth_disabled_create_does_not_require_an_account(store):
    created = await _create(
        store,
        _items(_model(), 1),
        user="anonymous-without-account",
        key_hash=None,
    )

    assert created["user_id"] == "anonymous-without-account"
    assert created["key_hash"] is None


async def test_create_waits_for_account_update_and_rechecks_status(pool, store):
    model = _model()
    async with pool.acquire() as blocker, blocker.transaction():
        await blocker.execute("SELECT 1 FROM users WHERE id = 'alice' FOR UPDATE")
        creating = asyncio.create_task(_create(store, _items(model, 1)))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(creating), timeout=0.05)
        await blocker.execute("UPDATE users SET status = 'deleted' WHERE id = 'alice'")

    with pytest.raises(BatchOwnerUnavailable):
        await creating
    assert await store.list_batches(user_id="alice", limit=10) == []


async def test_every_model_an_item_names_is_listed_on_the_batch(store):
    first, second = _model(), _model()
    items = [*_items(first, 1, prefix="a"), *_items(second, 1, prefix="b")]

    created = await _create(store, items, model_ids=[first])

    assert created["model_ids"] == [first, second]
    assert len(await _claim(store, second)) == 1


async def test_a_batch_at_the_request_cap_is_stored_whole_in_order(pool, store):
    model = _model()
    items = [{"custom_id": f"r{i}", "model_id": model, "request": {"i": i}} for i in range(50_000)]

    created = await _create(store, items)

    assert created["request_count"] == 50_000
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT custom_id, (request->>'i')::int AS i FROM batch_items "
            "WHERE batch_id = $1 ORDER BY id",
            created["id"],
        )
    assert [row["i"] for row in rows] == list(range(50_000))
    assert rows[-1]["custom_id"] == "r49999"


async def test_nul_characters_round_trip_through_every_payload_column(pool, store):
    model = _model()
    request = {"content": "a\x00b", "\x00key": {"nested": ["x\x00y"]}}
    metadata = {"note": "x\x00y"}
    items = [
        {"custom_id": "nul-ok", "model_id": model, "request": request},
        {"custom_id": "nul-error", "model_id": model, "request": {"content": "plain"}},
    ]
    created = await _create(store, items, metadata=metadata)
    ok, failed = await _claim(store, model)

    assert ok["request"] == request
    assert failed["request"] == {"content": "plain"}
    assert created["metadata"] == metadata

    response = {"choices": [{"message": {"content": "r\x00s"}}]}
    error = {"code": "upstream_error", "message": "e\x00f"}
    assert await store.complete_item(
        item_id=ok["id"],
        worker_id="worker-1",
        attempt=ok["attempts"],
        response=response,
        error=None,
        status_code=200,
    )
    assert await _complete(store, failed, error=error)

    results = {
        item["custom_id"]: item for item in await batch_results.read_all(store, created["id"])
    }
    assert results["nul-ok"]["response"] == response
    assert results["nul-ok"]["error"] is None
    assert results["nul-error"]["response"] is None
    assert results["nul-error"]["error"] == error

    async with pool.acquire() as conn:
        shapes = await conn.fetchrow(
            """
            SELECT jsonb_typeof(j.metadata) AS metadata,
                   jsonb_typeof(ok.request) AS request,
                   jsonb_typeof(plain.request) AS plain_request,
                   jsonb_typeof(ok.response) AS response,
                   jsonb_typeof(plain.error) AS error
            FROM batch_jobs AS j
            JOIN batch_items AS ok
              ON ok.batch_id = j.id AND ok.custom_id = 'nul-ok'
            JOIN batch_items AS plain
              ON plain.batch_id = j.id AND plain.custom_id = 'nul-error'
            WHERE j.id = $1
            """,
            created["id"],
        )
    assert dict(shapes) == {
        "metadata": "array",
        "request": "array",
        "plain_request": "object",
        "response": "array",
        "error": "array",
    }


async def test_a_late_completion_does_not_write_into_a_batch_being_deleted(pool, store):
    # The lease ran out while the worker still waited on the upstream, so the
    # delete went ahead; its rows are removed in slices, or once a download
    # lets go. The worker's late answer must not seal the batch -- and queue a
    # webhook for a batch that answers 404 -- as a deleted batch's would not.
    model = _model()
    created = await _create(store, _items(model, 1))
    (item,) = await _claim(store, model)
    await _expire_lease(pool, item["id"])
    await _execute(
        pool, "UPDATE batch_jobs SET delete_requested_at = now() WHERE id = $1", created["id"]
    )

    assert await _complete(store, item) is False

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT phase, completed_count FROM batch_jobs WHERE id = $1", created["id"]
        )
    assert (row["phase"], row["completed_count"]) == ("runnable", 0)
    assert await _statuses(pool, created["id"]) == ["running"]


@pytest.mark.parametrize("ending", ["expiry", "finalization", "fail"])
async def test_a_batch_being_deleted_queues_no_webhook(pool, store, ending):
    # Its rows stay while a download reads them, or while they go in slices.
    created = await _create(store, _items(_model(), 1))
    if ending == "finalization":
        # What a deletion cut short leaves: the batch, with its items gone.
        await _execute(pool, "DELETE FROM batch_items WHERE batch_id = $1", created["id"])
    await _execute(
        pool,
        "UPDATE batch_jobs SET delete_requested_at = now(), "
        "read_lease_until = now() + interval '1 hour', "
        "expires_at = CASE WHEN $2 THEN now() - interval '1 second' ELSE expires_at END "
        "WHERE id = $1",
        created["id"],
        ending == "expiry",
    )
    await _execute(
        pool,
        "INSERT INTO batch_webhooks (user_id, url, secret_encrypted) "
        "VALUES ('alice', 'https://hooks.example/batch', 'whsec_test')",
    )
    try:
        if ending == "fail":
            assert not await store.fail_batch(
                created["id"], {"code": "owner_unauthorized", "message": "no"}
            )
        else:
            await store.sweep(retention_days=7)

        async with pool.acquire() as conn:
            events = await conn.fetchval(
                "SELECT count(*) FROM batch_webhook_events WHERE batch_id = $1", created["id"]
            )
        assert events == 0
    finally:
        await _execute(pool, "DELETE FROM batch_webhooks WHERE user_id = 'alice'")


async def test_an_error_message_cut_inside_a_surrogate_pair_is_stored(store):
    # A provider's error message, truncated in UTF-16 units (an echoed emoji
    # cut in half), decodes to a lone surrogate. PostgreSQL refuses one in a
    # JSONB value, so the result could not be written: the request was left
    # to its lease and sent again at every one. It is stored with U+FFFD.
    model = _model()
    created = await _create(store, _items(model, 2))
    retried, failed = await _claim(store, model)
    cut = {"code": "upstream_error", "message": "Invalid content near 'ok \ud83d", "status": 502}

    assert await store.retry_item(
        item_id=retried["id"],
        worker_id="worker-1",
        attempt=retried["attempts"],
        next_attempt_at=datetime.now(UTC) + timedelta(hours=1),
        error=cut,
    )
    assert await _complete(store, failed, error={**cut, "message": "\ude00 then the rest"})

    results = {
        item["custom_id"]: item for item in await batch_results.read_all(store, created["id"])
    }
    assert results["req-0"]["error"]["message"] == "Invalid content near 'ok \ufffd"
    assert results["req-1"]["error"]["message"] == "\ufffd then the rest"
    # An intact pair is kept as it is.
    kept = {"message": "fine \U0001f600"}
    assert batch_store._load_json(batch_store._dump_json(kept)) == kept


async def test_json_envelope_preserves_reserved_shape_and_legacy_string_collisions():
    marker = batch_store._JSON_ENVELOPE_MARKER
    collision = [marker, "eyJsb29rcyI6ICJsaWtlIGFuIGVudmVsb3BlIn0="]
    malformed = [marker, "not-base64!"]
    object_collision = {marker: collision}
    legacy_string = f"{marker}:eyJsb29rcyI6ICJsZWdhY3kifQ=="

    assert batch_store._load_json(batch_store._dump_json(collision)) == collision
    assert batch_store._load_json(batch_store._dump_json(malformed)) == malformed
    assert batch_store._load_json(batch_store._dump_json(object_collision)) == object_collision
    assert batch_store._load_json(json.dumps(legacy_string)) == legacy_string
    assert batch_store._load_json(legacy_string) == legacy_string

    value = {"content": "a\x00b"}
    encoded = batch_store._dump_json(value)
    assert batch_store._load_json(encoded) == value
    assert batch_store._load_json(json.loads(encoded)) == value


async def test_model_ids_that_match_payload_envelope_stay_plain_json(store):
    marker = batch_store._JSON_ENVELOPE_MARKER
    collision = [marker, "eyJsb29rcyI6ICJsaWtlIGFuIGVudmVsb3BlIn0="]
    created = await _create(store, _items(marker, 1), model_ids=collision)

    assert created["model_ids"] == collision
    assert (await store.get_batch(created["id"]))["model_ids"] == collision
    assert await store.delete_batch(created["id"]) is True
    assert await store.get_batch(created["id"]) is None


async def test_active_batches_are_counted_per_user(store):
    model = _model()
    started = await _create(store, _items(model, 1))
    await _claim(store, model, limit=1)
    fresh = await _create(store, _items(model, 1))
    cancelled = await _create(store, _items(model, 1))
    await store.cancel_batch(cancelled["id"])
    await _create(store, _items(_model(), 1), user="bob")

    statuses = [(await store.get_batch(b["id"]))["status"] for b in (started, fresh, cancelled)]
    assert statuses == ["in_progress", "validating", "cancelled"]
    assert statuses[2] in TERMINAL_BATCH_STATUSES
    assert await store.count_active_batches("alice") == 2
    assert await store.count_active_batches("bob") == 1
    assert await store.count_active_batches("nobody") == 0


# -- claiming ------------------------------------------------------------------


async def test_queued_items_are_told_apart_from_claimed_and_finished_ones(store):
    """has_queued_items, read right after a claim, says whether the model has batch
    work left besides what was claimed: the on-demand proxy stops a GPU job on it."""
    model, other = _model(), _model()
    await _create(store, _items(model, 3))
    await _create(store, _items(other, 1))

    first = await _claim(store, model, limit=2)
    assert len(first) == 2
    assert await store.has_queued_items(model) is True

    last = await _claim(store, model, limit=2)
    assert len(last) == 1
    assert await store.has_queued_items(model) is False
    # Another model's queue is its own, and a model with no items has none.
    assert await store.has_queued_items(other) is True
    assert await store.has_queued_items(_model()) is False


async def test_queued_items_count_only_in_a_batch_that_may_still_run_them(store, pool):
    model = _model()
    batch = await _create(store, _items(model, 1))

    async def queued_in(status: str, phase: str = "runnable", paused: str = "NULL") -> bool:
        await _execute(
            pool,
            f"UPDATE batch_jobs SET status = $2, phase = $3, paused_until = {paused} WHERE id = $1",
            batch["id"],
            status,
            phase,
        )
        return await store.has_queued_items(model)

    assert await queued_in("validating", "validating") is True
    assert await queued_in("validating") is True
    assert await queued_in("in_progress") is True
    assert await queued_in("in_progress", paused="now() + interval '1 hour'") is True
    assert await queued_in("cancelling") is True
    # Staged items of a batch that expired before its file was validated.
    assert await queued_in("expired", "validating") is False
    # An item waiting for its retry is queued; a batch with none left has no work.
    assert await queued_in("in_progress") is True
    [item] = await _claim(store, model)
    assert await store.has_queued_items(model) is False
    assert await _retry(store, item, when=datetime.now(UTC) + timedelta(hours=1)) is True
    assert await store.has_queued_items(model) is True


async def test_asking_for_queued_items_never_reads_another_models_backlog(store, pool):
    """The scheduler asks between claims, so the answer must not cost a pass over the table."""
    big, small = _model(), _model()
    backlog = await _create(store, _items(big, 1))
    await _create(store, _items(small, 1))
    async with pool.acquire() as conn:
        # Enough rows that the planner has a real choice to make.
        await conn.execute(
            "INSERT INTO batch_items (batch_id, custom_id, model_id, request) "
            "SELECT $1, 'more-' || g, $2, '{}'::jsonb FROM generate_series(1, 20000) AS g",
            backlog["id"],
            big,
        )
        await conn.execute("ANALYZE batch_jobs, batch_items")

    statements: list[tuple[str, tuple[Any, ...]]] = []
    async with pool.acquire() as conn:

        class Recording:
            async def fetchval(self, sql: str, *args: Any) -> Any:
                statements.append((sql, args))
                return await conn.fetchval(sql, *args)

        recorded = BatchStore(SingleConnectionPool(Recording()))
        for model, expected in ((small, True), (_model(), False), (big, True)):
            assert await recorded.has_queued_items(model) is expected
        for sql, args in statements:
            plan = "\n".join(r[0] for r in await conn.fetch(f"EXPLAIN {sql}", *args))
            assert "Seq Scan on batch_items" not in plan, plan
    assert len(statements) == 3


async def test_a_claim_hands_the_worker_what_it_needs(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2), key_hash="hash-of-key")

    claimed = await _claim(store, model, worker="worker-a", limit=1, lease=120)

    assert len(claimed) == 1
    item = claimed[0]
    assert set(item) == {
        "id",
        "batch_id",
        "custom_id",
        "model_id",
        "request",
        "attempts",
        "attempt_seq",
        "error",
        "user_id",
        "key_hash",
        "api_surface",
        "target",
        "protocol_profile",
        "expires_at",
    }
    assert item["attempt_seq"] == 1
    assert (item["api_surface"], item["target"]) == ("openai_inline", "chat")
    assert item["batch_id"] == created["id"]
    assert item["custom_id"] == "req-0"
    assert item["model_id"] == model
    assert item["request"] == {"model": model, "messages": [{"role": "user", "content": "q0 ✓"}]}
    assert item["attempts"] == 1
    assert item["error"] is None
    assert (item["user_id"], item["key_hash"]) == ("alice", "hash-of-key")
    stored = (await _rows(pool, created["id"]))[0]
    assert (stored["status"], stored["claimed_by"]) == ("running", "worker-a")
    # The first claim sets both timestamps from the same PostgreSQL now().
    assert stored["lease_expires_at"] - stored["started_at"] == timedelta(seconds=120)
    batch = await store.get_batch(created["id"])
    assert batch["status"] == "in_progress"
    assert batch["in_progress_at"] is not None


async def test_a_claim_never_exceeds_the_models_cap_counting_live_leases(store):
    model = _model()
    await _create(store, _items(model, 10))

    first = await _claim(store, model, max_running=3)
    assert len(first) == 3
    # A second claim, by any worker, sees the three live leases.
    assert await _claim(store, model, worker="worker-2", max_running=3) == []
    assert len(await _claim(store, model, limit=1, max_running=5)) == 1
    assert len(await _claim(store, model, max_running=5)) == 1
    assert await _claim(store, model, max_running=5) == []

    assert await _complete(store, first[0])
    assert len(await _claim(store, model, max_running=5)) == 1
    # The cap lowered below what runs: nothing more until enough finish.
    assert await _claim(store, model, max_running=2) == []


async def test_an_idle_model_is_claimable_while_a_busy_one_is_at_its_cap(store):
    busy, idle = _model(), _model()
    await _create(store, [*_items(busy, 5, prefix="busy"), *_items(idle, 5, prefix="idle")])

    assert len(await _claim(store, busy, max_running=2)) == 2
    assert await _claim(store, busy, max_running=2) == []

    claimed = await _claim(store, idle, max_running=2)
    assert [item["model_id"] for item in claimed] == [idle, idle]


async def test_batches_take_turns(store):
    model = _model()
    older = await _create(store, _items(model, 3, prefix="a"))
    newer = await _create(store, _items(model, 3, prefix="b"))

    def picked(items):
        return [(item["batch_id"], item["custom_id"]) for item in items]

    # One user's batches take turns within a claim as well as across claims:
    # the older one first while neither has been served yet ...
    assert picked(await _claim(store, model, limit=2)) == [
        (older["id"], "a-0"),
        (newer["id"], "b-0"),
    ]
    # ... then the one served earlier in the last claim, so neither gets
    # ahead of the other ...
    assert picked(await _claim(store, model, limit=2)) == [
        (older["id"], "a-1"),
        (newer["id"], "b-1"),
    ]
    # ... and once one runs out of items, the next one fills the room.
    assert picked(await _claim(store, model, limit=3)) == [
        (older["id"], "a-2"),
        (newer["id"], "b-2"),
    ]
    assert await _claim(store, model) == []


async def test_a_claim_hands_a_user_no_more_than_the_room_the_worker_names(store):
    model = _model()
    first = await _create(store, _items(model, 4, prefix="a1"), user="alice")
    second = await _create(store, _items(model, 4, prefix="a2"), user="alice")
    await _create(store, _items(model, 4, prefix="b"), user="bob")

    async def claim(rooms: dict[str, int], limit: int = 10) -> list[dict[str, Any]]:
        return await store.claim_items(
            model_id=model,
            worker_id="worker-1",
            limit=limit,
            max_running=100,
            lease_seconds=300,
            user_rooms=rooms,
        )

    # A user at no room is skipped altogether; anyone not named is not capped.
    claimed = await claim({"alice": 0})
    assert [item["user_id"] for item in claimed] == ["bob"] * 4
    # A user with room gets that many, across all their batches together.
    claimed = await claim({"alice": 3})
    assert len(claimed) == 3
    assert {item["user_id"] for item in claimed} == {"alice"}
    assert {item["batch_id"] for item in claimed} == {first["id"], second["id"]}
    # Room never lets a claim past its own limit.
    assert len(await claim({"alice": 50}, limit=2)) == 2
    assert len(await claim({})) == 3


async def test_an_expired_lease_is_reclaimed_and_the_attempt_counts(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2))
    (lost,) = await _claim(store, model, worker="worker-1", limit=1)

    await _expire_lease(pool, lost["id"])
    (reclaimed,) = await _claim(store, model, worker="worker-2", limit=1, max_running=1)

    assert reclaimed["id"] == lost["id"]
    assert reclaimed["attempts"] == 2
    assert (await _rows(pool, created["id"]))[0]["claimed_by"] == "worker-2"
    # The reclaimed item is live again and fills the cap.
    assert await _claim(store, model, worker="worker-2", max_running=1) == []
    # The dead worker's late writes change nothing.
    assert await _complete(store, lost, worker="worker-1") is False
    assert await store.heartbeat(worker_id="worker-1", item_ids=[lost["id"]], lease_seconds=60) == 0
    assert await _complete(store, reclaimed, worker="worker-2") is True


async def test_an_expired_claim_cannot_start_an_upstream_request(pool, store):
    model = _model()
    await _create(store, _items(model, 1))
    (item,) = await _claim(store, model)
    await _expire_lease(pool, item["id"])

    # Authentication or admission may have outlasted this claim. The worker
    # must not start generation now that another worker may take the item.
    assert not await store.mark_dispatched(
        item_id=item["id"], worker_id="worker-1", attempt=item["attempt_seq"]
    )
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT dispatched_at FROM batch_attempts WHERE item_id = $1 AND attempt_no = $2",
                item["id"],
                item["attempt_seq"],
            )
            is None
        )

    (reclaimed,) = await _claim(store, model, worker="worker-2")
    assert await store.mark_dispatched(
        item_id=reclaimed["id"], worker_id="worker-2", attempt=reclaimed["attempt_seq"]
    )


async def test_a_claim_never_takes_an_item_the_claimant_says_it_is_running(pool, store):
    model = _model()
    await _create(store, _items(model, 2))
    (running,) = await _claim(store, model, limit=1)
    await _expire_lease(pool, running["id"])

    async def claim(exclude: list[int]) -> list[dict[str, Any]]:
        return await store.claim_items(
            model_id=model,
            worker_id="worker-1",
            limit=10,
            max_running=100,
            lease_seconds=300,
            exclude_ids=exclude,
        )

    # Its lease ran out, but its worker still runs it: only the other item.
    (other,) = await claim([running["id"]])
    assert other["id"] != running["id"]
    assert await claim([running["id"], other["id"]]) == []
    # Its own run still records its outcome under the claim it holds.
    assert await _complete(store, running) is True


async def test_paused_expired_and_cancelled_batches_give_nothing(pool, store):
    model = _model()
    paused = await _create(store, _items(model, 1), user="carol")
    overdue = await _create(store, _items(model, 1), user="dave")
    cancelled = await _create(store, _items(model, 1), user="erin")
    await store.pause_user_batches("carol", datetime.now(UTC) + timedelta(hours=1))
    await _execute(
        pool,
        "UPDATE batch_jobs SET expires_at = now() - interval '1 second' WHERE id = $1",
        overdue["id"],
    )
    await store.cancel_batch(cancelled["id"])

    assert await _claim(store, model) == []
    assert await store.active_models() == []

    await store.pause_user_batches("carol", datetime.now(UTC) - timedelta(seconds=1))
    assert await store.active_models() == [model]
    assert [item["batch_id"] for item in await _claim(store, model)] == [paused["id"]]


async def test_active_models_lists_each_claimable_model_once(store):
    first, second, third = sorted([_model(), _model(), _model()])
    await _create(store, [*_items(first, 1, prefix="a"), *_items(second, 1, prefix="b")])
    await _create(store, _items(second, 1))
    await _create(store, _items(third, 1), user="carol")
    await store.pause_user_batches("carol", datetime.now(UTC) + timedelta(hours=1))

    assert await store.active_models() == [first, second]


async def test_a_retried_item_waits_for_its_next_attempt(pool, store):
    model = _model()
    created = await _create(store, _items(model, 1))
    (item,) = await _claim(store, model)

    assert await _retry(store, item, when=datetime.now(UTC) + timedelta(hours=1))
    stored = (await _rows(pool, created["id"]))[0]
    assert (stored["status"], stored["attempts"], stored["claimed_by"]) == ("queued", 1, None)
    assert await _claim(store, model) == []

    await _execute(
        pool,
        "UPDATE batch_items SET next_attempt_at = now() - interval '1 second' WHERE id = $1",
        item["id"],
    )
    (again,) = await _claim(store, model)
    assert again["id"] == item["id"]
    assert again["attempts"] == 2
    assert again["error"] == RATE_LIMITED


async def test_concurrent_claims_never_exceed_the_cap(store):
    model = _model()
    await _create(store, _items(model, 40))

    for _ in range(4):
        claims = await asyncio.gather(
            *(_claim(store, model, worker=f"worker-{n}", limit=4, max_running=6) for n in range(5))
        )
        claimed = [item for claim in claims for item in claim]
        assert len(claimed) == 6
        assert len({item["id"] for item in claimed}) == 6
        for n, claim in enumerate(claims):
            for item in claim:
                assert await _complete(store, item, worker=f"worker-{n}")


async def test_expired_heartbeat_cannot_race_a_claim_past_the_cap(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2))
    (expired,) = await _claim(store, model, worker="worker-1", limit=1, max_running=1)
    await _expire_lease(pool, expired["id"])

    counted = asyncio.Event()
    resume_claim = asyncio.Event()
    racing_store = BatchStore(
        _PauseAfterStatementPool(
            pool,
            "SELECT count(*) FROM batch_items",
            counted,
            resume_claim,
        )
    )
    claiming = asyncio.create_task(
        _claim(racing_store, model, worker="worker-2", limit=1, max_running=1)
    )
    await asyncio.wait_for(counted.wait(), timeout=5)

    heartbeat_started = asyncio.Event()
    heartbeat_acquired = asyncio.Event()
    no_pause = asyncio.Event()
    no_pause.set()
    heartbeat_store = BatchStore(
        _PauseAfterStatementPool(
            pool,
            "SELECT pg_advisory_xact_lock",
            heartbeat_acquired,
            no_pause,
            heartbeat_started,
        )
    )
    renewing = asyncio.create_task(
        heartbeat_store.heartbeat(
            worker_id="worker-1",
            item_ids=[expired["id"]],
            lease_seconds=3600,
        )
    )
    try:
        await asyncio.wait_for(heartbeat_started.wait(), timeout=5)
        assert not renewing.done()
    finally:
        resume_claim.set()

    (reclaimed,) = await asyncio.wait_for(claiming, timeout=5)
    assert await asyncio.wait_for(renewing, timeout=5) == 0
    assert reclaimed["id"] == expired["id"]
    assert reclaimed["attempts"] == 2
    rows = await _rows(pool, created["id"])
    assert [(row["status"], row["claimed_by"]) for row in rows] == [
        ("running", "worker-2"),
        ("queued", None),
    ]


async def test_uncommitted_live_heartbeat_blocks_a_claim_until_renewed(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2))
    queued, running = await _claim(store, model, worker="worker-1", limit=2, max_running=2)
    assert await store.release_item(
        item_id=queued["id"], worker_id="worker-1", attempt=queued["attempts"]
    )
    await _execute(
        pool,
        "UPDATE batch_items "
        "SET lease_expires_at = clock_timestamp() + interval '2 seconds' WHERE id = $1",
        running["id"],
    )

    updated = asyncio.Event()
    resume_heartbeat = asyncio.Event()
    heartbeat_store = BatchStore(
        _PauseAfterStatementPool(
            pool,
            "SET lease_expires_at = clock_timestamp()",
            updated,
            resume_heartbeat,
        )
    )
    renewing = asyncio.create_task(
        heartbeat_store.heartbeat(
            worker_id="worker-1", item_ids=[running["id"]], lease_seconds=3600
        )
    )
    await asyncio.wait_for(updated.wait(), timeout=5)
    async with pool.acquire() as conn:
        remaining = await conn.fetchval(
            "SELECT GREATEST(EXTRACT(EPOCH FROM "
            "(lease_expires_at - clock_timestamp())), 0) "
            "FROM batch_items WHERE id = $1",
            running["id"],
        )
    await asyncio.sleep(float(remaining) + 0.05)

    claim_started = asyncio.Event()
    claim_acquired = asyncio.Event()
    no_pause = asyncio.Event()
    no_pause.set()
    claim_store = BatchStore(
        _PauseAfterStatementPool(
            pool,
            "SELECT pg_advisory_xact_lock",
            claim_acquired,
            no_pause,
            claim_started,
        )
    )
    claiming = asyncio.create_task(
        _claim(claim_store, model, worker="worker-2", limit=1, max_running=1)
    )
    try:
        await asyncio.wait_for(claim_started.wait(), timeout=5)
        assert not claiming.done()
    finally:
        resume_heartbeat.set()

    assert await asyncio.wait_for(renewing, timeout=5) == 1
    assert await asyncio.wait_for(claiming, timeout=5) == []
    rows = await _rows(pool, created["id"])
    assert [(row["status"], row["claimed_by"]) for row in rows] == [
        ("queued", None),
        ("running", "worker-1"),
    ]


async def test_a_zero_cap_or_limit_claims_nothing(store):
    model = _model()
    await _create(store, _items(model, 2))

    assert await _claim(store, model, max_running=0) == []
    assert await _claim(store, model, limit=0) == []
    assert await _claim(store, "model-without-batches") == []


# -- worker writes -------------------------------------------------------------


async def test_worker_writes_apply_only_under_the_current_claim(pool, store):
    model = _model()
    created = await _create(store, _items(model, 1))
    (item,) = await _claim(store, model, worker="worker-1")

    assert await _complete(store, item, worker="worker-2") is False
    assert await _complete(store, item, attempt=2) is False
    assert (
        await store.retry_item(
            item_id=item["id"],
            worker_id="worker-2",
            attempt=1,
            next_attempt_at=datetime.now(UTC),
            error=RATE_LIMITED,
        )
        is False
    )
    assert await store.release_item(item_id=item["id"], worker_id="worker-1", attempt=0) is False
    assert await _complete(store, {"id": 10**12, "attempt_seq": 1}) is False
    stored = (await _rows(pool, created["id"]))[0]
    assert (stored["status"], stored["attempts"], stored["claimed_by"]) == (
        "running",
        1,
        "worker-1",
    )

    assert await _complete(store, item) is True
    assert await _complete(store, item) is False
    assert await _retry(store, item) is False
    assert await store.release_item(item_id=item["id"], worker_id="worker-1", attempt=1) is False
    batch = await store.get_batch(created["id"])
    assert (batch["completed_count"], batch["failed_count"]) == (1, 0)


async def test_completions_count_cost_and_complete_the_batch(store):
    model = _model()
    created = await _create(store, _items(model, 3))
    first, second, third = await _claim(store, model)
    invalid = {"code": "invalid_request", "message": "bad request", "status": 400}

    assert await _complete(store, first, cost=0.25)
    assert await _complete(store, second, error=invalid)
    midway = await store.get_batch(created["id"])
    assert midway["status"] == "in_progress"
    assert (midway["completed_count"], midway["failed_count"]) == (1, 1)
    assert midway["cost_usd"] == pytest.approx(0.25)

    assert await _complete(store, third, cost=0.5)
    done = await store.get_batch(created["id"])
    assert done["status"] == "completed"
    assert done["completed_at"] is not None
    assert (done["completed_count"], done["failed_count"]) == (2, 1)
    assert done["cost_usd"] == pytest.approx(0.75)

    results = {r["custom_id"]: r for r in await batch_results.read_all(store, created["id"])}
    ok = results["req-0"]
    assert ok["status"] == "completed"
    assert ok["status_code"] == 200
    assert ok["response"] == {"id": f"chatcmpl-{first['id']}", "choices": []}
    assert ok["error"] is None
    assert (ok["prompt_tokens"], ok["completion_tokens"]) == (10, 5)
    assert ok["cost_usd"] == pytest.approx(0.25)
    assert ok["request_id"] == f"req-{first['id']}"
    assert ok["completed_at"] is not None
    failed = results["req-1"]
    assert failed["status"] == "failed"
    assert failed["status_code"] == 400
    assert failed["response"] is None
    assert failed["error"] == invalid
    assert failed["cost_usd"] is None


async def test_concurrent_completions_lose_no_count_and_finalize_the_batch(store):
    model = _model()
    created = await _create(store, _items(model, 6))
    claimed = await _claim(store, model)

    assert all(await asyncio.gather(*(_complete(store, item, cost=0.1) for item in claimed)))

    batch = await store.get_batch(created["id"])
    assert batch["status"] == "completed"
    assert (batch["completed_count"], batch["failed_count"]) == (6, 0)
    assert batch["cost_usd"] == pytest.approx(0.6)


async def test_a_non_finite_cost_is_not_added_to_the_batch(store):
    model = _model()
    created = await _create(store, _items(model, 2))
    first, second = await _claim(store, model)

    assert await _complete(store, first, cost=float("nan"))
    assert await _complete(store, second, cost=0.5)

    batch = await store.get_batch(created["id"])
    assert batch["cost_usd"] == pytest.approx(0.5)
    assert (await batch_results.read_all(store, created["id"]))[0]["cost_usd"] is None


async def test_a_retry_keeps_the_attempt_and_a_release_hands_it_back(pool, store):
    model = _model()
    created = await _create(store, _items(model, 1))
    (item,) = await _claim(store, model)

    assert await _retry(store, item)
    stored = (await _rows(pool, created["id"]))[0]
    assert (stored["status"], stored["attempts"]) == ("queued", 1)
    (second,) = await _claim(store, model)
    assert (second["attempts"], second["error"]) == (2, RATE_LIMITED)

    # Writes are fenced on the claim's attempt_seq, which never goes back.
    assert await store.release_item(
        item_id=item["id"], worker_id="worker-1", attempt=second["attempt_seq"]
    )
    stored = (await _rows(pool, created["id"]))[0]
    assert (stored["status"], stored["attempts"], stored["claimed_by"]) == ("queued", 1, None)
    (third,) = await _claim(store, model)
    assert (third["attempts"], third["error"]) == (2, RATE_LIMITED)
    # A released claim's token cannot fence the newer claim of the same count.
    assert third["attempt_seq"] == second["attempt_seq"] + 1
    assert not await store.release_item(
        item_id=item["id"], worker_id="worker-1", attempt=second["attempt_seq"]
    )

    later = datetime.now(UTC) + timedelta(minutes=5)
    assert await store.release_item(
        item_id=item["id"],
        worker_id="worker-1",
        attempt=third["attempt_seq"],
        next_attempt_at=later,
    )
    assert await _claim(store, model) == []
    assert (await store.get_batch(created["id"]))["status"] == "in_progress"


async def test_heartbeat_extends_only_the_workers_running_leases(pool, store):
    model = _model()
    created = await _create(store, _items(model, 3))
    mine = await _claim(store, model, worker="worker-1", limit=2, lease=60)
    (theirs,) = await _claim(store, model, worker="worker-2", limit=1, lease=60)

    touched = await store.heartbeat(
        worker_id="worker-1",
        item_ids=[item["id"] for item in [*mine, theirs]],
        lease_seconds=3600,
    )

    assert touched == 2
    leases = {row["id"]: row["lease_expires_at"] for row in await _rows(pool, created["id"])}
    soon = datetime.now(UTC) + timedelta(seconds=120)
    assert all(leases[item["id"]] > soon for item in mine)
    assert leases[theirs["id"]] < soon

    assert await _complete(store, mine[0])
    ids = [item["id"] for item in mine]
    assert await store.heartbeat(worker_id="worker-1", item_ids=ids, lease_seconds=60) == 1
    assert await store.heartbeat(worker_id="worker-1", item_ids=[], lease_seconds=60) == 0


async def test_multi_model_heartbeats_take_locks_in_one_order(store):
    first_model, second_model = sorted((_model(), _model()))
    await _create(
        store,
        [
            *_items(first_model, 1, prefix="first"),
            *_items(second_model, 1, prefix="second"),
        ],
    )
    (first_item,) = await _claim(store, first_model, worker="worker-1")
    (second_item,) = await _claim(store, second_model, worker="worker-1")

    touched = await asyncio.wait_for(
        asyncio.gather(
            store.heartbeat(
                worker_id="worker-1",
                item_ids=[first_item["id"], second_item["id"]],
                lease_seconds=3600,
            ),
            store.heartbeat(
                worker_id="worker-1",
                item_ids=[second_item["id"], first_item["id"]],
                lease_seconds=3600,
            ),
        ),
        timeout=2,
    )
    assert touched == [2, 2]


# -- cancel, fail, pause -------------------------------------------------------


async def test_cancelling_with_nothing_running_is_immediate(pool, store):
    model = _model()
    created = await _create(store, _items(model, 3))

    cancelled = await store.cancel_batch(created["id"])

    assert cancelled["status"] == "cancelled"
    assert cancelled["cancelling_at"] is not None
    assert cancelled["cancelled_at"] is not None
    assert (cancelled["completed_count"], cancelled["failed_count"]) == (0, 0)
    assert await _statuses(pool, created["id"]) == ["cancelled"] * 3
    assert await _claim(store, model) == []
    assert await store.get_batch(created["id"]) == cancelled


async def test_cancel_while_an_item_runs_waits_for_it(pool, store):
    model = _model()
    created = await _create(store, _items(model, 3))
    (running,) = await _claim(store, model, limit=1)

    cancelling = await store.cancel_batch(created["id"], user_id="alice")

    assert cancelling["status"] == "cancelling"
    assert cancelling["cancelling_at"] is not None
    assert cancelling["cancelled_at"] is None
    assert await _statuses(pool, created["id"]) == ["running", "cancelled", "cancelled"]
    assert await _claim(store, model) == []
    assert await store.count_active_batches("alice") == 1

    assert await _complete(store, running)
    cancelled = await store.get_batch(created["id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["cancelled_at"] is not None
    assert cancelled["completed_count"] == 1


async def test_a_retry_during_cancelling_does_not_resurrect_the_item(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2))
    first, second = await _claim(store, model)
    assert (await store.cancel_batch(created["id"]))["status"] == "cancelling"

    assert await _retry(store, first)
    assert await _statuses(pool, created["id"]) == ["cancelled", "running"]
    assert (await store.get_batch(created["id"]))["status"] == "cancelling"
    assert await _claim(store, model) == []

    assert await store.release_item(item_id=second["id"], worker_id="worker-1", attempt=1)
    assert await _statuses(pool, created["id"]) == ["cancelled", "cancelled"]
    assert (await store.get_batch(created["id"]))["status"] == "cancelled"
    # Late writes of either attempt change nothing.
    assert await _retry(store, first) is False
    assert await _complete(store, second) is False
    assert (await store.get_batch(created["id"]))["status"] == "cancelled"


async def test_an_item_cancelled_before_its_retry_keeps_no_earlier_error(pool, store):
    # Its export line says "batch_cancelled": the message of the attempt that
    # failed before, a rate limit here, would explain something else.
    model = _model()
    created = await _create(store, _items(model, 1))
    (item,) = await _claim(store, model)
    assert await _retry(store, item, when=datetime.now(UTC) + timedelta(hours=1))

    await store.cancel_batch(created["id"])

    (row,) = await _rows(pool, created["id"])
    assert (row["status"], row["error"]) == ("cancelled", None)
    line = json.loads(result_line(row))
    assert line["error"] == {
        "code": "batch_cancelled",
        "message": "The batch was cancelled before this request ran.",
    }


async def test_a_cancel_racing_a_claim_is_never_lost(pool, store):
    model = _model()
    for _ in range(5):
        created = await _create(store, _items(model, 4))

        claimed, _ = await asyncio.gather(
            _claim(store, model, limit=2), store.cancel_batch(created["id"])
        )

        # Whichever ran first, nothing is left queued, and the claim never
        # turns the batch back to in_progress.
        statuses = await _statuses(pool, created["id"])
        assert "queued" not in statuses
        assert statuses.count("running") == len(claimed)
        expected = "cancelling" if claimed else "cancelled"
        assert (await store.get_batch(created["id"]))["status"] == expected
        for item in claimed:
            assert await _complete(store, item)
        assert (await store.get_batch(created["id"]))["status"] == "cancelled"


async def test_cancel_leaves_other_owners_and_finished_batches_alone(store):
    model = _model()
    created = await _create(store, _items(model, 1))

    assert await store.cancel_batch(created["id"], user_id="bob") is None
    assert (await store.get_batch(created["id"]))["status"] == "validating"
    assert await store.cancel_batch("batch_unknown") is None

    (item,) = await _claim(store, model)
    assert await _complete(store, item)
    finished = await store.get_batch(created["id"])
    assert finished["status"] == "completed"
    assert await store.cancel_batch(created["id"]) == finished


async def test_fail_batch_fails_the_queued_items_and_lets_running_ones_finish(pool, store):
    model = _model()
    created = await _create(store, _items(model, 3))
    first, second = await _claim(store, model, limit=2)
    unauthorized = {"code": "owner_unauthorized", "message": "API key revoked"}

    assert await store.fail_batch(created["id"], unauthorized) is True

    failed = await store.get_batch(created["id"])
    assert failed["status"] == "failed"
    assert failed["failed_at"] is not None
    assert failed["error"] == unauthorized
    assert failed["failed_count"] == 1
    third = (await batch_results.read_all(store, created["id"]))[2]
    assert third["status"] == "failed"
    assert third["error"]["code"] == "batch_failed"
    assert third["completed_at"] is not None
    assert await _claim(store, model) == []

    assert await _complete(store, first)
    assert await store.release_item(item_id=second["id"], worker_id="worker-1", attempt=1)
    after = await store.get_batch(created["id"])
    assert after["status"] == "failed"
    assert (after["completed_count"], after["failed_count"]) == (1, 2)
    assert await _statuses(pool, created["id"]) == ["completed", "failed", "failed"]

    assert await store.fail_batch(created["id"], unauthorized) is False
    assert await store.fail_batch("batch_unknown", unauthorized) is False
    assert (await store.cancel_batch(created["id"]))["status"] == "failed"


async def test_a_cancel_in_progress_is_not_overridden_by_a_failure(store):
    model = _model()
    created = await _create(store, _items(model, 2))
    await _claim(store, model, limit=1)
    await store.cancel_batch(created["id"])

    assert (
        await store.fail_batch(created["id"], {"code": "owner_unauthorized", "message": "x"})
        is False
    )
    assert (await store.get_batch(created["id"]))["status"] == "cancelling"


async def test_pausing_holds_back_only_that_users_claimable_batches(store):
    model, other = _model(), _model()
    started = await _create(store, _items(model, 2))
    await _claim(store, model, limit=1)
    fresh = await _create(store, _items(model, 2))
    finished = await _create(store, _items(model, 1))
    await store.cancel_batch(finished["id"])
    await _create(store, _items(other, 1), user="bob")
    until = datetime.now(UTC) + timedelta(hours=1)

    assert await store.pause_user_batches("alice", until) == 2

    for batch in (started, fresh):
        assert (await store.get_batch(batch["id"]))["paused_until"] == until
    assert (await store.get_batch(finished["id"]))["paused_until"] is None
    assert await _claim(store, model) == []
    assert len(await _claim(store, other)) == 1


async def test_pausing_by_key_holds_back_only_that_keys_batches(store):
    """A key that spent its own budget: the account's other keys keep running."""
    model = _model()
    # Not alice: claims feed the per-user fairness state that later tests of hers read.
    spent = await _create(store, _items(model, 1), user="erin", key_hash="spent-key")
    other = await _create(store, _items(model, 1), user="erin", key_hash="other-key")
    until = datetime.now(UTC) + timedelta(hours=1)

    assert await store.pause_user_batches("erin", until, "key_budget", key_hash="spent-key") == 1

    assert (await store.get_batch(spent["id"]))["paused_until"] == until
    assert (await store.get_batch(other["id"]))["paused_until"] is None
    assert [item["batch_id"] for item in await _claim(store, model)] == [other["id"]]


async def test_a_pause_is_lifted_for_one_reason_and_for_the_users_given(store):
    """A restore of an organization: its members' batches continue, and no others."""
    model = _model()
    suspended = PAUSE_ORGANIZATION_SUSPENDED
    until = datetime.now(UTC) + timedelta(hours=1)
    waiting = await _create(store, _items(model, 1), user="erin")
    second = await _create(store, _items(model, 1), user="dave")
    other_reason = await _create(store, _items(model, 1), user="carol")
    other_user = await _create(store, _items(model, 1), user="bob")
    for user in ("erin", "dave", "bob"):
        assert await store.pause_user_batches(user, until, suspended) == 1
    assert await store.pause_user_batches("carol", until, "monthly_quota") == 1
    assert await _claim(store, model) == []

    # Carol is paused for her own quota, and Bob is not one of the users given.
    lifted = await store.clear_user_batch_pauses(["erin", "dave", "carol"], suspended)

    assert lifted == 2
    for batch in (waiting, second):
        row = await store.get_batch(batch["id"])
        assert (row["paused_until"], row["paused_reason"]) == (None, None)
    assert (await store.get_batch(other_reason["id"]))["paused_reason"] == "monthly_quota"
    assert (await store.get_batch(other_user["id"]))["paused_until"] == until
    # They are claimed at the next pass: they do not wait for the pause to run out.
    claimed = {item["batch_id"] for item in await _claim(store, model)}
    assert claimed == {waiting["id"], second["id"]}
    # Nothing left to lift, and nobody to lift it for.
    assert await store.clear_user_batch_pauses(["erin", "dave"], suspended) == 0
    assert await store.clear_user_batch_pauses([], suspended) == 0


# -- sweep ---------------------------------------------------------------------


async def test_sweep_expires_overdue_batches(pool, store):
    model = _model()
    overdue = await _create(store, _items(model, 3))
    (running,) = await _claim(store, model, limit=1)
    assert running["batch_id"] == overdue["id"]
    # Created after the claim: claims share a model fairly across owners, so
    # with both waiting the single claim above may take bob's item instead.
    on_time = await _create(store, _items(model, 1), user="bob")
    await _execute(
        pool,
        "UPDATE batch_jobs SET expires_at = now() - interval '1 second' WHERE id = $1",
        overdue["id"],
    )

    assert await store.sweep(retention_days=7) == {"expired": 1, "finalized": 0, "purged": 0}

    expired = await store.get_batch(overdue["id"])
    assert expired["status"] == "expired"
    assert expired["expired_at"] is not None
    assert expired["failed_count"] == 2
    assert await _statuses(pool, overdue["id"]) == ["running", "expired", "expired"]
    second = (await batch_results.read_all(store, overdue["id"]))[1]
    assert second["error"]["code"] == "batch_expired"
    assert (await store.get_batch(on_time["id"]))["status"] == "validating"

    # The item already running finishes normally; the batch stays expired.
    assert await _complete(store, running)
    after = await store.get_batch(overdue["id"])
    assert after["status"] == "expired"
    assert (after["completed_count"], after["failed_count"]) == (1, 2)
    assert await store.sweep(retention_days=7) == {"expired": 0, "finalized": 0, "purged": 0}


async def test_a_batch_with_no_window_is_claimed_run_and_never_expired(pool, store):
    model = _model()
    created = await _create(store, _items(model, 3), window=None)
    assert created["expires_at"] is None
    # Weeks old: any window it could have had is long over.
    await _execute(
        pool,
        "UPDATE batch_jobs SET created_at = now() - interval '30 days' WHERE id = $1",
        created["id"],
    )

    assert model in await store.active_models()
    first, second, third = await _claim(store, model)
    assert {item["batch_id"] for item in (first, second, third)} == {created["id"]}
    assert first["expires_at"] is None
    assert await _complete(store, first)
    assert await _retry(store, second)
    assert await store.sweep(retention_days=7) == {"expired": 0, "finalized": 0, "purged": 0}
    assert (await store.get_batch(created["id"]))["status"] == "in_progress"

    # The retried item is claimed again; the batch finishes like any other.
    (again,) = await _claim(store, model)
    assert again["id"] == second["id"]
    assert await _complete(store, again)
    assert await _complete(store, third)
    done = await store.get_batch(created["id"])
    assert done["status"] == "completed"
    assert done["expires_at"] is None
    assert (done["completed_count"], done["failed_count"], done["expired_count"]) == (3, 0, 0)
    assert await store.sweep(retention_days=7) == {"expired": 0, "finalized": 0, "purged": 0}


async def test_sweep_finalizes_what_no_worker_will_finish(pool, store):
    model = _model()
    # Cancelling, its last running item abandoned by a worker that died.
    cancelling = await _create(store, _items(model, 2))
    done, abandoned = await _claim(store, model)
    await store.cancel_batch(cancelling["id"])
    assert await _complete(store, done)
    await _expire_lease(pool, abandoned["id"])
    # In progress with nothing left open (as if its last write had been lost).
    drained = await _create(store, _items(model, 2), user="bob")
    await _claim(store, model)
    await _execute(
        pool, "UPDATE batch_items SET status = 'completed' WHERE batch_id = $1", drained["id"]
    )
    # Failed, a running item abandoned: it takes the failure, the batch stays.
    failed = await _create(store, _items(model, 1), user="carol")
    (stuck,) = await _claim(store, model)
    await store.fail_batch(failed["id"], {"code": "owner_unauthorized", "message": "x"})
    await _expire_lease(pool, stuck["id"])

    # The failed batch is final already, but (stored by this version) it is
    # sealed only once its last running item settles: that counts too.
    assert await store.sweep(retention_days=7) == {"expired": 0, "finalized": 3, "purged": 0}

    assert (await store.get_batch(cancelling["id"]))["status"] == "cancelled"
    assert await _statuses(pool, cancelling["id"]) == ["completed", "cancelled"]
    assert (await store.get_batch(drained["id"]))["status"] == "completed"
    failed_now = await store.get_batch(failed["id"])
    assert (failed_now["status"], failed_now["failed_count"]) == ("failed", 1)
    assert await _statuses(pool, failed["id"]) == ["failed"]
    assert await _complete(store, abandoned) is False


async def test_sweep_purges_finished_batches_past_retention(pool, store):
    model = _model()
    old_done = await _create(store, _items(model, 2))
    recent_done = await _create(store, _items(model, 1))
    old_cancelled = await _create(store, _items(model, 1))
    old_active = await _create(store, _items(model, 1), user="bob")
    await store.cancel_batch(old_cancelled["id"])
    for item in await _claim(store, model, limit=10):
        if item["batch_id"] in (old_done["id"], recent_done["id"]):
            assert await _complete(store, item)
    await _execute(
        pool,
        # Results are final from the sealing on; stored before phases existed,
        # from the final status. Both are backdated, as a real batch has both.
        "UPDATE batch_jobs SET completed_at = now() - interval '8 days', "
        "sealed_at = now() - interval '8 days' WHERE id = $1",
        old_done["id"],
    )
    await _execute(
        pool,
        # Results are final from the sealing on; stored before phases existed,
        # from the final status. Both are backdated, as a real batch has both.
        "UPDATE batch_jobs SET completed_at = now() - interval '6 days', "
        "sealed_at = now() - interval '6 days' WHERE id = $1",
        recent_done["id"],
    )
    await _execute(
        pool,
        # Results are final from the sealing on; stored before phases existed,
        # from the final status. Both are backdated, as a real batch has both.
        "UPDATE batch_jobs SET cancelled_at = now() - interval '30 days', "
        "sealed_at = now() - interval '30 days' WHERE id = $1",
        old_cancelled["id"],
    )
    await _execute(
        pool,
        "UPDATE batch_jobs SET created_at = now() - interval '30 days' WHERE id = $1",
        old_active["id"],
    )

    assert await store.sweep(retention_days=7) == {"expired": 0, "finalized": 0, "purged": 2}

    assert await store.get_batch(old_done["id"]) is None
    assert await store.get_batch(old_cancelled["id"]) is None
    assert await _rows(pool, old_done["id"]) == []
    assert (await store.get_batch(recent_done["id"]))["status"] == "completed"
    assert (await store.get_batch(old_active["id"]))["status"] == "in_progress"
    assert (await store.sweep(retention_days=5))["purged"] == 1
    assert await store.get_batch(recent_done["id"]) is None


async def _finished(store: BatchStore, pool: Any, *, days_ago: int) -> str:
    """A completed batch whose results became final *days_ago* days ago; its id."""
    model = _model()
    created = await _create(store, _items(model, 1))
    for item in await _claim(store, model):
        assert await _complete(store, item)
    await _execute(
        pool,
        "UPDATE batch_jobs SET completed_at = now() - make_interval(days => $2), "
        "sealed_at = now() - make_interval(days => $2) WHERE id = $1",
        created["id"],
        days_ago,
    )
    return created["id"]


class _OneConnection:
    """A pool of one connection, so a query logger on it sees all a sweep sends."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def acquire(self) -> Any:
        conn = self._conn

        class _Acquired:
            async def __aenter__(self) -> Any:
                return conn

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Acquired()


async def test_a_sweep_finds_the_batches_it_purges_in_one_read(pool, store):
    """Finding a purgeable batch reads every finished one: once a sweep, not once a batch."""
    gone = [await _finished(store, pool, days_ago=8 + i) for i in range(3)]
    kept = await _finished(store, pool, days_ago=1)
    sent: list[str] = []

    def _record(query: Any) -> None:
        sent.append(" ".join(query.query.split()))

    async with pool.acquire() as conn:
        conn.add_query_logger(_record)
        try:
            counts = await BatchStore(_OneConnection(conn)).sweep(retention_days=7)
            await asyncio.sleep(0)  # the logger is called soon after each statement
        finally:
            conn.remove_query_logger(_record)

    assert counts["purged"] == 3
    assert [await batch_rows.batch_exists(store, batch_id) for batch_id in gone] == [False] * 3
    assert await batch_rows.batch_exists(store, kept)
    searches = [s for s in sent if "j.id <> ALL(" in s]
    purges = [s for s in sent if s.startswith("WITH victim AS")]
    assert (len(searches), len(purges)) == (1, 3)


async def test_the_purge_takes_the_oldest_first_and_the_next_sweep_the_rest(
    pool, store, monkeypatch
):
    monkeypatch.setattr(batch_store, "_PURGE_LIMIT", 2)
    newest = await _finished(store, pool, days_ago=8)
    oldest = await _finished(store, pool, days_ago=30)
    middle = await _finished(store, pool, days_ago=20)
    deleted = await _finished(store, pool, days_ago=1)
    # A deletion waiting for a download counts from when it was asked for.
    await _execute(
        pool,
        "UPDATE batch_jobs SET delete_requested_at = now() - interval '25 days' WHERE id = $1",
        deleted,
    )

    assert (await store.sweep(retention_days=7))["purged"] == 2
    remaining = {
        b for b in (oldest, deleted, middle, newest) if await batch_rows.batch_exists(store, b)
    }
    assert remaining == {middle, newest}
    assert (await store.sweep(retention_days=7))["purged"] == 2
    assert not await batch_rows.batch_exists(store, middle)
    assert not await batch_rows.batch_exists(store, newest)


async def test_a_batch_another_sweep_holds_is_skipped_for_the_next_one(pool, store, monkeypatch):
    """As a statement per batch skipping locked rows did: the budget goes to the next batches."""
    monkeypatch.setattr(batch_store, "_PURGE_LIMIT", 2)
    held = await _finished(store, pool, days_ago=30)
    second = await _finished(store, pool, days_ago=20)
    third = await _finished(store, pool, days_ago=10)
    holder = await pool.acquire()
    holding = holder.transaction()
    await holding.start()
    try:
        await holder.execute("SELECT 1 FROM batch_jobs WHERE id = $1 FOR UPDATE", held)
        counts = await store.sweep(retention_days=7)
    finally:
        await holding.rollback()
        await pool.release(holder)

    assert counts["purged"] == 2
    assert await batch_rows.batch_exists(store, held)
    assert not await batch_rows.batch_exists(store, second)
    assert not await batch_rows.batch_exists(store, third)


async def _finished_with(store: BatchStore, pool: Any, count: int, *, days_ago: int) -> str:
    """A completed batch of *count* items, each with an attempt, ended *days_ago* days ago."""
    model = _model()
    created = await _create(store, _items(model, count))
    for item in await _claim(store, model, limit=count):
        assert await _complete(store, item)
    await _execute(
        pool,
        "UPDATE batch_jobs SET completed_at = now() - make_interval(days => $2), "
        "sealed_at = now() - make_interval(days => $2) WHERE id = $1",
        created["id"],
        days_ago,
    )
    return created["id"]


async def _attempts(pool: Any, batch_id: str) -> int:
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT count(*) FROM batch_attempts WHERE batch_id = $1", batch_id
        )


async def test_a_purge_takes_a_large_batch_apart_a_slice_at_a_time(pool, store, monkeypatch):
    """One statement cascading to every item could outlast the statement timeout."""
    monkeypatch.setattr(batch_store, "_ERASE_ITEMS_PER_STATEMENT", 2)
    big = await _finished_with(store, pool, 7, days_ago=30)
    sent: list[str] = []

    def _record(query: Any) -> None:
        sent.append(" ".join(query.query.split()))

    async with pool.acquire() as conn:
        conn.add_query_logger(_record)
        try:
            await BatchStore(_OneConnection(conn)).sweep(retention_days=7)
            await asyncio.sleep(0)
        finally:
            conn.remove_query_logger(_record)

    assert not await batch_rows.batch_exists(store, big)
    assert await _rows(pool, big) == []
    assert await _attempts(pool, big) == 0
    # Seven items in slices of two; the batch row goes with the last slice.
    slices = [s for s in sent if s.startswith("DELETE FROM batch_items")]
    assert len(slices) == 4
    assert len([s for s in sent if s.startswith("WITH victim AS")]) == 1


async def test_a_purge_that_fails_goes_on_with_the_others_and_finishes_later(
    pool, store, monkeypatch
):
    monkeypatch.setattr(batch_store, "_ERASE_ITEMS_PER_STATEMENT", 2)
    oldest = await _finished_with(store, pool, 5, days_ago=30)
    newer = await _finished_with(store, pool, 1, days_ago=20)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO batch_read_leases (lease_id, batch_id, file_id, expires_at) "
            "VALUES ($1, NULL, NULL, now() - interval '1 minute')",
            f"lease-{uuid.uuid4().hex}",
        )
    real = BatchStore._delete_item_slice
    calls = 0

    async def timing_out(conn: Any, batch_id: str) -> bool:
        nonlocal calls
        if batch_id == oldest:
            calls += 1
            if calls == 2:
                raise TimeoutError("canceling statement due to statement timeout")
        return await real(conn, batch_id)

    monkeypatch.setattr(BatchStore, "_delete_item_slice", staticmethod(timing_out))

    assert (await store.sweep(retention_days=7))["purged"] == 1
    assert not await batch_rows.batch_exists(store, newer)
    # The first slice stayed deleted; the batch is hidden and stays purgeable.
    assert len(await _rows(pool, oldest)) == 3
    assert await store.get_batch(oldest) is None
    # The steps after the purge still ran.
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval("SELECT count(*) FROM batch_read_leases WHERE expires_at <= now()")
            == 0
        )

    monkeypatch.setattr(BatchStore, "_delete_item_slice", staticmethod(real))
    assert (await store.sweep(retention_days=7))["purged"] == 1
    assert not await batch_rows.batch_exists(store, oldest)
    assert await _rows(pool, oldest) == []


# -- deletes ---------------------------------------------------------------------


async def test_delete_takes_a_large_batch_apart_outside_the_model_lock(pool, store, monkeypatch):
    """A model's claims and heartbeats wait on its lock, so the slices must not hold it."""
    monkeypatch.setattr(batch_store, "_ERASE_ITEMS_PER_STATEMENT", 2)
    model = _model()
    created = await _create(store, _items(model, 5))
    for item in await _claim(store, model, limit=2):
        assert await _complete(store, item)
    real = BatchStore._delete_item_slice
    free: list[bool] = []

    async def checking(conn: Any, batch_id: str) -> bool:
        async with pool.acquire() as other, other.transaction():
            free.append(
                await other.fetchval(
                    "SELECT pg_try_advisory_xact_lock($1, hashtext($2))",
                    batch_store._CLAIM_LOCK_CLASS,
                    model,
                )
            )
        return await real(conn, batch_id)

    monkeypatch.setattr(BatchStore, "_delete_item_slice", staticmethod(checking))

    assert await store.delete_batch(created["id"], user_id="alice")

    assert free == [True, True, True]
    assert not await batch_rows.batch_exists(store, created["id"])
    assert await _rows(pool, created["id"]) == []
    assert await _attempts(pool, created["id"]) == 0


async def test_a_delete_cut_short_is_finished_by_the_sweep(pool, store, monkeypatch):
    monkeypatch.setattr(batch_store, "_ERASE_ITEMS_PER_STATEMENT", 2)
    model = _model()
    created = await _create(store, _items(model, 5))
    real = BatchStore._delete_item_slice
    calls = 0

    async def timing_out(conn: Any, batch_id: str) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TimeoutError("canceling statement due to statement timeout")
        return await real(conn, batch_id)

    monkeypatch.setattr(BatchStore, "_delete_item_slice", staticmethod(timing_out))

    # The deletion is committed: the batch is gone for its owner at once.
    assert await store.delete_batch(created["id"], user_id="alice")
    assert await store.get_batch(created["id"]) is None
    assert len(await _rows(pool, created["id"])) == 3
    assert not await store.delete_batch(created["id"], user_id="alice")

    monkeypatch.setattr(BatchStore, "_delete_item_slice", staticmethod(real))
    assert (await store.sweep(retention_days=7))["purged"] == 1
    assert not await batch_rows.batch_exists(store, created["id"])
    assert await _rows(pool, created["id"]) == []


async def test_a_delete_answers_in_its_time_and_leaves_the_rest_to_the_sweep(
    pool, store, monkeypatch
):
    """A batch of tens of thousands of items takes too many slices to wait for."""
    monkeypatch.setattr(batch_store, "_ERASE_ITEMS_PER_STATEMENT", 2)
    monkeypatch.setattr(batch_store, "_DELETE_INLINE_SECONDS", 0.0)
    model = _model()
    created = await _create(store, _items(model, 5))
    small = await _create(store, _items(model, 1))

    assert await store.delete_batch(created["id"], user_id="alice")
    # One slice, then the answer: the batch is gone for its owner already.
    assert await store.get_batch(created["id"]) is None
    assert len(await _rows(pool, created["id"])) == 3
    assert not await store.delete_batch(created["id"], user_id="alice")
    # A batch its first slice takes whole is deleted before the answer.
    assert await store.delete_batch(small["id"], user_id="alice")
    assert not await batch_rows.batch_exists(store, small["id"])

    assert (await store.sweep(retention_days=7))["purged"] == 1
    assert not await batch_rows.batch_exists(store, created["id"])
    assert await _rows(pool, created["id"]) == []


async def test_the_hourly_create_cap_counts_batches_however_they_ended(pool, store):
    """A finished batch stops counting as unfinished, but its requests stay stored."""
    model = _model()

    async def create(user: str = "alice") -> dict[str, Any]:
        return await store.create_batch(
            batch_id=f"batch_{uuid.uuid4().hex}",
            user_id=user,
            key_hash="key-hash",
            endpoint=ENDPOINT,
            model_ids=[model],
            items=_items(model, 1),
            metadata=None,
            completion_window_seconds=3600,
            max_active=10,
            max_per_hour=2,
        )

    first, second = await create(), await create()
    await _execute(
        pool,
        "UPDATE batch_jobs SET status = 'cancelled', cancelled_at = now() "
        "WHERE id = ANY($1::text[])",
        [first["id"], second["id"]],
    )
    with pytest.raises(BatchLimitExceeded) as refused:
        await create()
    assert (refused.value.kind, refused.value.limit, refused.value.current) == (
        "batches_per_hour",
        2,
        2,
    )
    # A slot frees when the first is an hour old: about an hour from now.
    assert 3590 < refused.value.retry_after <= 3600
    # The precheck, without the lock, refuses the same way. With the first 50
    # minutes old a slot frees in 10; under a lowered cap of 1, only when the
    # second is an hour old too.
    await _execute(
        pool,
        "UPDATE batch_jobs SET created_at = now() - interval '50 minutes' WHERE id = $1",
        first["id"],
    )
    with pytest.raises(BatchLimitExceeded) as prechecked:
        await store.precheck_creates_per_hour("alice", 2)
    assert (prechecked.value.kind, prechecked.value.current) == ("batches_per_hour", 2)
    assert 590 < prechecked.value.retry_after <= 600
    with pytest.raises(BatchLimitExceeded) as lowered:
        await store.precheck_creates_per_hour("alice", 1)
    assert 3590 < lowered.value.retry_after <= 3600
    await store.precheck_creates_per_hour("alice", 3)
    # Someone else is not held back, and an hour later the first stops counting.
    await create(user="bob")
    await _execute(
        pool,
        "UPDATE batch_jobs SET created_at = now() - interval '61 minutes' WHERE id = $1",
        first["id"],
    )
    await create()
    # A deleted batch no longer holds its requests: it stops counting once purged.
    assert await store.delete_batch(second["id"], user_id="alice")
    await create()


async def test_delete_waits_until_live_items_finish(pool, store):
    model = _model()
    created = await _create(store, _items(model, 3))
    (running,) = await _claim(store, model, limit=1)

    assert await store.delete_batch(created["id"], user_id="bob") is False
    with pytest.raises(BatchDeleteInProgress):
        await store.delete_batch(created["id"], user_id="alice")
    assert await store.get_batch(created["id"]) is not None

    assert await _complete(store, running)
    # The batch is still active with queued items, but no upstream call is live.
    assert (await store.get_batch(created["id"]))["status"] == "in_progress"
    assert await store.delete_batch(created["id"], user_id="alice") is True
    assert await store.get_batch(created["id"]) is None
    assert await _rows(pool, created["id"]) == []
    assert await store.delete_batch(created["id"]) is False


async def test_a_terminal_batch_with_a_live_item_cannot_be_deleted(store):
    model = _model()
    created = await _create(store, _items(model, 2))
    (running,) = await _claim(store, model, limit=1)
    assert await store.fail_batch(
        created["id"],
        {"code": "owner_unauthorized", "message": "owner key was revoked"},
    )
    assert (await store.get_batch(created["id"]))["status"] == "failed"

    with pytest.raises(BatchDeleteInProgress):
        await store.delete_batch(created["id"])

    assert await _complete(store, running)
    assert await store.delete_batch(created["id"]) is True


async def test_a_running_item_with_an_expired_lease_does_not_block_delete(pool, store):
    model = _model()
    created = await _create(store, _items(model, 1))
    (expired,) = await _claim(store, model)
    await _expire_lease(pool, expired["id"])

    assert await store.delete_batch(created["id"]) is True
    assert (
        await store.heartbeat(worker_id="worker-1", item_ids=[expired["id"]], lease_seconds=60) == 0
    )
    assert await _complete(store, expired) is False


async def test_rejected_delete_cannot_suppress_a_live_heartbeat(pool, store):
    model = _model()
    created = await _create(store, _items(model, 1))
    (running,) = await _claim(store, model, worker="worker-1", lease=60)

    checked = asyncio.Event()
    resume_delete = asyncio.Event()
    delete_store = BatchStore(
        _PauseAfterStatementPool(
            pool,
            "SELECT EXISTS (SELECT 1 FROM batch_items",
            checked,
            resume_delete,
        )
    )
    deleting = asyncio.create_task(delete_store.delete_batch(created["id"]))
    await asyncio.wait_for(checked.wait(), timeout=5)

    heartbeat_started = asyncio.Event()
    heartbeat_acquired = asyncio.Event()
    no_pause = asyncio.Event()
    no_pause.set()
    heartbeat_store = BatchStore(
        _PauseAfterStatementPool(
            pool,
            "SELECT pg_advisory_xact_lock",
            heartbeat_acquired,
            no_pause,
            heartbeat_started,
        )
    )
    renewing = asyncio.create_task(
        heartbeat_store.heartbeat(
            worker_id="worker-1",
            item_ids=[running["id"]],
            lease_seconds=3600,
        )
    )
    try:
        await asyncio.wait_for(heartbeat_started.wait(), timeout=5)
        assert not renewing.done()
    finally:
        resume_delete.set()

    with pytest.raises(BatchDeleteInProgress):
        await asyncio.wait_for(deleting, timeout=5)
    assert await asyncio.wait_for(renewing, timeout=5) == 1
    assert await store.get_batch(created["id"]) is not None


async def test_a_hard_delete_purges_every_batch_of_that_user_only(pool, store):
    model = _model()
    mine = [await _create(store, _items(model, 2)) for _ in range(2)]
    theirs = await _create(store, _items(model, 2), user="bob")
    await _claim(store, model, limit=1)

    assert await store.delete_user_batches("alice") == 2

    for batch in mine:
        assert await store.get_batch(batch["id"]) is None
        assert await _rows(pool, batch["id"]) == []
    assert (await store.get_batch(theirs["id"]))["user_id"] == "bob"
    assert len(await _rows(pool, theirs["id"])) == 2
    assert await store.delete_user_batches("alice") == 0


async def test_a_hard_delete_takes_a_large_batch_apart_a_slice_at_a_time(pool, store, monkeypatch):
    monkeypatch.setattr(batch_store, "_ERASE_ITEMS_PER_STATEMENT", 2)
    model = _model()
    big = await _create(store, _items(model, 7))
    small = await _create(store, _items(model, 1, prefix="s"))
    theirs = await _create(store, _items(model, 3), user="bob")
    claimed = await _claim(store, model, limit=3)
    for item in claimed:
        await _complete(store, item)

    assert await store.delete_user_batches("alice") == 2

    for batch in (big, small):
        assert await store.get_batch(batch["id"]) is None
        assert await _rows(pool, batch["id"]) == []
    async with pool.acquire() as conn:
        left = await conn.fetchval(
            "SELECT count(*) FROM batch_attempts WHERE batch_id = ANY($1::text[])",
            [big["id"], small["id"]],
        )
    assert left == 0
    assert len(await _rows(pool, theirs["id"])) == 3


async def test_a_batch_stores_responses_up_to_its_budget_then_none(pool, store):
    model = _model()
    created = await _create(store, _items(model, 4))
    claimed = await _claim(store, model, limit=4)
    response = {"id": "chatcmpl-x", "choices": [{"message": {"content": "y" * 1000}}]}
    size = len(json.dumps(response))
    budget = 2 * size + size // 2

    async def complete(item: dict[str, Any], body: dict[str, Any]) -> bool:
        return await store.complete_item(
            item_id=item["id"],
            worker_id="worker-1",
            attempt=item["attempt_seq"],
            response=body,
            error=None,
            status_code=200,
            cost_usd=0.01,
            max_batch_result_bytes=budget,
        )

    assert not store.result_budget_spent(created["id"], budget)
    assert await complete(claimed[0], response)
    assert await complete(claimed[1], response)
    assert not store.result_budget_spent(created["id"], budget)
    # The third does not fit: not stored, failed, its cost still counted ...
    assert await complete(claimed[2], response)
    # ... and from then on the budget is spent, even for a small response.
    assert store.result_budget_spent(created["id"], budget)
    assert await complete(claimed[3], {"small": True})

    results = {r["id"]: r for r in await batch_results.read_all(store, created["id"])}
    assert [results[i["id"]]["status"] for i in claimed] == [
        "completed",
        "completed",
        "failed",
        "failed",
    ]
    assert results[claimed[2]["id"]]["response"] is None
    assert results[claimed[2]["id"]]["error"]["code"] == "result_too_large"
    batch = await store.get_batch(created["id"])
    assert (batch["completed_count"], batch["failed_count"]) == (2, 2)
    assert batch["cost_usd"] == pytest.approx(0.04)


def _budget_completion(store: BatchStore, budget: int):
    """``complete_item`` for a successful response under a batch result *budget*."""

    async def complete(item: dict[str, Any], body: dict[str, Any], *, attempt=None) -> bool:
        return await store.complete_item(
            item_id=item["id"],
            worker_id="worker-1",
            attempt=item["attempt_seq"] if attempt is None else attempt,
            response=body,
            error=None,
            status_code=200,
            cost_usd=0.01,
            max_batch_result_bytes=budget,
        )

    return complete


def _size(body: dict[str, Any]) -> int:
    """What a response counts against its batch's result budget."""
    return len(batch_store._dump_json(body))


def _fail_first_settle(store: BatchStore, monkeypatch, *, hold: asyncio.Event | None = None):
    """Make the first completion's transaction fail at its last step, after every write.

    With *hold*, that completion waits there (holding the batch's row lock)
    until *hold* is set. Returns an event set once it got there, and a list
    that receives the backend pid of its connection.
    """
    real_settle = store._settle
    reached = asyncio.Event()
    holder: list[int] = []

    async def settle(conn: Any, batch_id: str, status: str) -> str | None:
        if not reached.is_set():
            holder.append(conn.get_server_pid())
            reached.set()
            if hold is not None:
                await hold.wait()
            raise RuntimeError("the completion's transaction fails after its writes")
        return await real_settle(conn, batch_id, status)

    monkeypatch.setattr(store, "_settle", settle)
    return reached, holder


async def test_an_overflow_rolled_back_leaves_the_batch_budget_unspent(pool, store, monkeypatch):
    model = _model()
    created = await _create(store, _items(model, 3))
    first, overflow, later = await _claim(store, model, limit=3)
    small, big = {"text": "s" * 100}, {"text": "b" * 2000}
    budget = _size(small) + _size(big) - 1
    complete = _budget_completion(store, budget)
    assert await complete(first, small)

    _fail_first_settle(store, monkeypatch)
    with pytest.raises(RuntimeError):
        await complete(overflow, big)

    # Rolled back, the overflow was never recorded: the budget is not spent,
    # and a later response that fits is stored.
    assert not store.result_budget_spent(created["id"], budget)
    assert await complete(later, small)
    results = {r["id"]: r for r in await batch_results.read_all(store, created["id"])}
    assert results[later["id"]]["status"] == "completed"
    assert results[later["id"]]["response"] == small
    assert results[overflow["id"]]["status"] == "running"


async def test_an_overflow_from_a_stale_claim_leaves_the_batch_budget_unspent(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2))
    first, reclaimed = await _claim(store, model, limit=2)
    small, big = {"text": "s" * 100}, {"text": "b" * 2000}
    budget = _size(small) + _size(big) - 1
    complete = _budget_completion(store, budget)
    assert await complete(first, small)

    # A worker whose claim was superseded (a later attempt owns the item)
    # writes nothing, so its overflow changes nothing either.
    await _execute(
        pool, "UPDATE batch_items SET attempt_seq = attempt_seq + 1 WHERE id = $1", reclaimed["id"]
    )
    assert not await complete(reclaimed, big)
    assert not store.result_budget_spent(created["id"], budget)

    # The current claim's response, which fits, is stored.
    assert await complete(reclaimed, small, attempt=reclaimed["attempt_seq"] + 1)
    results = {r["id"]: r for r in await batch_results.read_all(store, created["id"])}
    assert results[reclaimed["id"]]["status"] == "completed"
    assert results[reclaimed["id"]]["response"] == small


@pytest.mark.parametrize("waiter", ["same_process", "other_process"])
async def test_a_rolled_back_response_is_not_counted_by_the_completion_waiting_on_it(
    pool, store, monkeypatch, waiter
):
    model = _model()
    created = await _create(store, _items(model, 2))
    failing, waiting = await _claim(store, model, limit=2)
    response = {"text": "r" * 500}
    budget = _size(response)  # room for exactly one response
    complete = _budget_completion(store, budget)
    # Another process has a store (and a budget count) of its own.
    complete_waiting = (
        complete if waiter == "same_process" else _budget_completion(BatchStore(pool), budget)
    )
    release = asyncio.Event()
    reached, holder = _fail_first_settle(store, monkeypatch, hold=release)

    first = asyncio.create_task(complete(failing, response))
    await asyncio.wait_for(reached.wait(), timeout=10)
    second = asyncio.create_task(complete_waiting(waiting, response))
    try:
        if waiter == "same_process":
            # It waits for the first completion's turn at the batch's budget.
            done, _ = await asyncio.wait({second}, timeout=0.3)
            assert second not in done
        else:
            # It queues on the batch's row lock the first completion holds.
            async with pool.acquire() as conn:
                for _ in range(200):
                    if await conn.fetchval(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE $1 = ANY(pg_blocking_pids(pid))",
                        holder[0],
                    ):
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise AssertionError("the second completion never waited for the batch's lock")
    finally:
        release.set()
    with pytest.raises(RuntimeError):
        await first

    # The first rolled back and counted nothing: the second finds the whole
    # budget free and stores its response.
    assert await second
    results = {r["id"]: r for r in await batch_results.read_all(store, created["id"])}
    assert results[waiting["id"]]["status"] == "completed"
    assert results[waiting["id"]]["response"] == response
    assert results[failing["id"]]["status"] == "running"


class _PauseReleaseAfterTransaction:
    """A pool that, once armed, holds back the next connection that ran a transaction.

    The connection's transaction has committed (or rolled back) by then; the
    caller is paused while the connection is being handed back, until
    ``resume`` is set. Armed with ``lose_answer``, the caller instead gets an
    error once the connection is back, as when a commit's answer is lost.
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._armed = False
        self._lose_answer = False
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)

    def arm(self, *, lose_answer: bool = False) -> None:
        self._armed = True
        self._lose_answer = lose_answer

    def acquire(self) -> Any:
        return _PausingAcquire(self)


class _PausingAcquire:
    def __init__(self, owner: _PauseReleaseAfterTransaction) -> None:
        self._owner = owner
        self._inner = owner._pool.acquire()
        self._transacted = False

    async def __aenter__(self) -> Any:
        conn = await self._inner.__aenter__()
        acquire = self

        class _Conn:
            def __getattr__(self, name: str) -> Any:
                return getattr(conn, name)

            def transaction(self, *args: Any, **kwargs: Any) -> Any:
                acquire._transacted = True
                return conn.transaction(*args, **kwargs)

        return _Conn()

    async def __aexit__(self, *exc: Any) -> Any:
        owner = self._owner
        if self._transacted and owner._armed:
            owner._armed = False
            if owner._lose_answer:
                await self._inner.__aexit__(*exc)
                raise ConnectionResetError("the connection dropped before the commit was answered")
            owner.paused.set()
            await owner.resume.wait()
        return await self._inner.__aexit__(*exc)


async def test_a_committed_overflow_spends_the_budget_before_the_next_completion_judges(pool):
    pausing = _PauseReleaseAfterTransaction(pool)
    store = BatchStore(pausing)
    model = _model()
    created = await _create(store, _items(model, 3))
    first, overflow, later = await _claim(store, model, limit=3)
    small, big = {"text": "s" * 100}, {"text": "b" * 2000}
    budget = _size(small) + _size(big) - 1
    complete = _budget_completion(store, budget)
    assert await complete(first, small)

    # The overflow's failure commits; its completion is then held while it
    # hands its connection back, before it can say the budget is spent.
    pausing.arm()
    overflowing = asyncio.create_task(complete(overflow, big))
    following = None
    try:
        await asyncio.wait_for(pausing.paused.wait(), timeout=10)
        async with pool.acquire() as conn:
            code = await conn.fetchval(
                "SELECT error->>'code' FROM batch_items WHERE id = $1", overflow["id"]
            )
        assert code == "result_too_large"

        # The next completion of the batch in this process is judged only
        # after that committed state is published: its small response is
        # refused too.
        following = asyncio.create_task(complete(later, small))
        done, _ = await asyncio.wait({following}, timeout=0.5)
        judged_early = following in done
    finally:
        # Always let the held completion hand its connection back.
        pausing.resume.set()
        assert await overflowing
        if following is not None:
            assert await following
    assert not judged_early, "the next completion was judged before the overflow published"

    results = {r["id"]: r for r in await batch_results.read_all(store, created["id"])}
    assert results[later["id"]]["status"] == "failed"
    assert results[later["id"]]["error"]["code"] == "result_too_large"
    assert results[later["id"]]["response"] is None
    assert store.result_budget_spent(created["id"], budget)


async def _spend_the_budget(complete, first, overflow) -> None:
    """Store *first*'s small response, then commit *overflow*'s ``result_too_large``."""
    assert await complete(first, {"text": "s" * 100})
    assert await complete(overflow, {"text": "b" * 2000})


def _spendable_budget() -> int:
    """Room for the small response of :func:`_spend_the_budget` and two more, not the big one."""
    return 3 * _size({"text": "s" * 100}) + 10


async def _assert_refused_small(store: BatchStore, complete, batch_id: str, item) -> None:
    small = {"text": "s" * 100}
    assert await complete(item, small)
    results = {r["id"]: r for r in await batch_results.read_all(store, batch_id)}
    assert results[item["id"]]["status"] == "failed"
    assert results[item["id"]]["error"]["code"] == "result_too_large"
    assert results[item["id"]]["response"] is None


@pytest.mark.parametrize("failure", ["rolled_back", "cancelled", "answer_lost"])
async def test_a_later_failed_completion_keeps_the_committed_spent_budget(
    pool, monkeypatch, failure
):
    pausing = _PauseReleaseAfterTransaction(pool)
    store = BatchStore(pausing)
    model = _model()
    created = await _create(store, _items(model, 4))
    first, overflow, in_flight, later = await _claim(store, model, limit=4)
    budget = _spendable_budget()
    complete = _budget_completion(store, budget)
    await _spend_the_budget(complete, first, overflow)
    assert store.result_budget_spent(created["id"], budget)

    # Another request already in flight records its (small) response, and
    # that completion fails: rolled back at its last step, cancelled while
    # there, or committed with its answer lost on the way back.
    small = {"text": "s" * 100}
    if failure == "rolled_back":
        _fail_first_settle(store, monkeypatch)
        with pytest.raises(RuntimeError):
            await complete(in_flight, small)
    elif failure == "cancelled":
        reached, _ = _fail_first_settle(store, monkeypatch, hold=asyncio.Event())
        task = asyncio.create_task(complete(in_flight, small))
        await asyncio.wait_for(reached.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        pausing.arm(lose_answer=True)
        with pytest.raises(ConnectionResetError):
            await complete(in_flight, small)
        # The scheduler records again; the write it lost track of had committed.
        assert not await complete(in_flight, small)

    # The spent budget was committed before, and stays spent: the scheduler
    # still sees it, and a later small response is still refused.
    assert store.result_budget_spent(created["id"], budget)
    await _assert_refused_small(store, complete, created["id"], later)


async def test_an_overflow_whose_commit_answer_was_lost_spends_the_budget_on_retry(pool):
    pausing = _PauseReleaseAfterTransaction(pool)
    store = BatchStore(pausing)
    model = _model()
    created = await _create(store, _items(model, 3))
    first, overflow, later = await _claim(store, model, limit=3)
    budget = _spendable_budget()
    complete = _budget_completion(store, budget)
    assert await complete(first, {"text": "s" * 100})

    # The overflow's failure commits, but its answer is lost: this process
    # cannot tell whether it did, so it says nothing until it reads again.
    pausing.arm(lose_answer=True)
    with pytest.raises(ConnectionResetError):
        await complete(overflow, {"text": "b" * 2000})
    # The scheduler's retry finds the write already made, and reads the
    # committed state while judging it: the budget is spent.
    assert not await complete(overflow, {"text": "b" * 2000})
    assert store.result_budget_spent(created["id"], budget)
    await _assert_refused_small(store, complete, created["id"], later)


async def test_a_new_process_finds_a_spent_budget_in_the_stored_failures(pool, store):
    model = _model()
    created = await _create(store, _items(model, 3))
    first, overflow, later = await _claim(store, model, limit=3)
    budget = _spendable_budget()
    await _spend_the_budget(_budget_completion(store, budget), first, overflow)

    # The stored responses alone fit the budget; the failure says it was spent.
    fresh = BatchStore(pool)
    assert not fresh.result_budget_spent(created["id"], budget)
    await _assert_refused_small(fresh, _budget_completion(fresh, budget), created["id"], later)
    assert fresh.result_budget_spent(created["id"], budget)


async def test_concurrent_completions_of_a_batch_share_its_budget(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2))
    one, two = await _claim(store, model, limit=2)
    response = {"text": "r" * 500}
    budget = _size(response) + _size(response) // 2  # one fits, two do not
    complete = _budget_completion(store, budget)

    assert all(await asyncio.gather(complete(one, response), complete(two, response)))

    results = await batch_results.read_all(store, created["id"])
    assert sorted(r["status"] for r in results) == ["completed", "failed"]
    (refused,) = [r for r in results if r["status"] == "failed"]
    assert refused["error"]["code"] == "result_too_large"
    assert store.result_budget_spent(created["id"], budget)


async def test_a_new_process_counts_the_responses_a_batch_already_stored(pool, store):
    model = _model()
    created = await _create(store, _items(model, 2))
    first, second = await _claim(store, model, limit=2)
    response = {"data": [{"embedding": [0.123456789] * 500}]}
    assert await _complete(store, first)
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE batch_items SET response = $2::jsonb WHERE id = $1",
            first["id"],
            json.dumps(response),
        )

    # Another process (a store of its own) starts its count from what is stored.
    fresh = BatchStore(pool)
    assert await fresh.complete_item(
        item_id=second["id"],
        worker_id="worker-1",
        attempt=second["attempt_seq"],
        response=response,
        error=None,
        status_code=200,
        # Room for exactly this one response, and none for the one stored.
        max_batch_result_bytes=len(json.dumps(response)),
    )
    (_, result) = await batch_results.read_all(fresh, created["id"])
    assert result["error"]["code"] == "result_too_large"


# -- admin -----------------------------------------------------------------------


async def test_model_limits_are_set_replaced_and_removed(pool, store):
    assert await store.list_model_limits() == {}

    await store.set_model_limit("model-a", 3, "admin-1")
    await store.set_model_limit("model-b", 0, None)
    assert await store.list_model_limits() == {"model-a": 3, "model-b": 0}

    await store.set_model_limit("model-a", 5, "admin-2")
    assert await store.list_model_limits() == {"model-a": 5, "model-b": 0}
    async with pool.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT updated_by FROM batch_model_limits WHERE model_id = 'model-a'"
            )
            == "admin-2"
        )
    with pytest.raises(ValueError):
        await store.set_model_limit("model-a", -1, "admin-1")

    assert await store.delete_model_limit("model-a") is True
    assert await store.delete_model_limit("model-a") is False
    assert await store.list_model_limits() == {"model-b": 0}


async def test_model_stats_count_live_running_and_queued_items(pool, store):
    first, second = _model(), _model()
    await _create(store, [*_items(first, 3, prefix="a"), *_items(second, 2, prefix="b")])
    finished = await _create(store, _items(first, 1))

    claimed = await _claim(store, first, limit=1)
    (done,) = [item for item in await _claim(store, first) if item["batch_id"] == finished["id"]]
    assert await _complete(store, done)

    stats = await store.model_stats()
    assert stats == {
        first: {"running": 1 + 2, "queued": 0},
        second: {"running": 0, "queued": 2},
    }

    await _expire_lease(pool, claimed[0]["id"])
    assert (await store.model_stats())[first] == {"running": 2, "queued": 0}


async def _health_scene(pool: Any, store: BatchStore) -> tuple[str, dict[str, Any], datetime]:
    """One model's open work in every state the health view tells apart.

    Alice's batch: one request running, one whose lease ran out, one backing
    off after a 429, three ready. Bob's batch paused for his quota; Carol's
    being deleted.
    """
    model = _model()
    running = await _create(store, _items(model, 6, prefix="a"))
    await _create(store, _items(model, 2, prefix="p"), user="bob")
    held = await _create(store, _items(model, 1, prefix="h"), user="carol")
    await _execute(
        pool, "UPDATE batch_jobs SET delete_requested_at = now() WHERE id = $1", held["id"]
    )
    assert await store.pause_user_batches("bob", datetime.now(UTC) + timedelta(hours=1), "quota")

    stalled, backing_off, live = await _claim(store, model, limit=3)
    assert {item["batch_id"] for item in (stalled, backing_off, live)} == {running["id"]}
    await _expire_lease(pool, stalled["id"])
    retry_at = datetime.now(UTC) + timedelta(minutes=10)
    assert await _retry(store, backing_off, when=retry_at)
    return model, running, retry_at


async def test_health_tells_running_stalled_ready_backing_off_paused_and_held_apart(pool, store):
    model, _, retry_at = await _health_scene(pool, store)
    await store.publish_interactive_load(process_id="worker-1", load={model: 2})
    await store.publish_interactive_load(process_id="worker-idle", load={})

    health = await store.health(seen_seconds=30, load_ttl_seconds=10)

    [row] = [row for row in health["models"] if row["model_id"] == model]
    counts = {key: row[key] for key in ("running", "stalled", "ready", "backing_off")}
    assert counts == {"running": 1, "stalled": 1, "ready": 3, "backing_off": 1}
    assert (row["paused"], row["held"], row["retrying"]) == (2, 1, 1)
    assert "ready_owners" not in row
    assert row["oldest_ready_at"] is not None
    assert abs(row["next_retry_at"] - retry_at) < timedelta(seconds=1)
    assert health["interactive"] == {model: 2}

    workers = {worker["worker_id"]: worker for worker in health["workers"]}
    holder = workers["worker-1"]
    assert (holder["running"], holder["stalled"]) == (1, 1)
    # Its earliest lease is the one that ran out.
    assert holder["lease_expires_at"] < datetime.now(UTC)
    assert holder["seen_at"] is not None
    idle = workers["worker-idle"]
    assert (idle["running"], idle["stalled"], idle["lease_expires_at"]) == (0, 0, None)

    [pause] = health["paused"]
    assert (pause["reason"], pause["batches"], pause["users"]) == ("quota", 1, 1)


async def test_health_forgets_a_worker_not_seen_lately_that_holds_nothing(pool, store):
    model = _model()
    await store.publish_interactive_load(process_id="worker-gone", load={})
    await store.publish_interactive_load(process_id="worker-quiet", load={model: 4})
    await _execute(
        pool,
        "UPDATE batch_interactive_load SET updated_at = now() - interval '1 minute' "
        "WHERE process_id = 'worker-gone'",
    )
    await _execute(
        pool,
        "UPDATE batch_interactive_load SET updated_at = now() - interval '20 seconds' "
        "WHERE process_id = 'worker-quiet'",
    )

    health = await store.health(seen_seconds=30, load_ttl_seconds=10)

    listed = {worker["worker_id"] for worker in health["workers"]}
    assert "worker-gone" not in listed
    # Still listed, but its load is past the workers' TTL: they no longer yield to it.
    assert "worker-quiet" in listed
    assert model not in health["interactive"]


async def test_health_counts_only_a_batch_that_would_run_as_paused(pool, store):
    model = _model()
    paused = await _create(store, _items(model, 2))
    assert await store.pause_user_batches("alice", datetime.now(UTC) + timedelta(hours=1), "quota")
    # A cancel under way leaves the pause behind: its requests are held, not paused.
    await _execute(pool, "UPDATE batch_jobs SET status = 'cancelling' WHERE id = $1", paused["id"])

    health = await store.health(seen_seconds=30, load_ttl_seconds=10)

    [row] = [row for row in health["models"] if row["model_id"] == model]
    assert (row["paused"], row["held"]) == (0, 2)
    assert health["paused"] == []


async def test_batch_activity_counts_each_batchs_open_requests_by_state(pool, store):
    model, running, retry_at = await _health_scene(pool, store)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT b.user_id, b.id FROM batch_jobs b "
            "JOIN batch_items i ON i.batch_id = b.id "
            "WHERE i.model_id = $1 AND b.user_id <> 'alice'",
            model,
        )
    others = {row["user_id"]: row["id"] for row in rows}
    paused, held = others["bob"], others["carol"]
    finished_model = _model()
    finished = await _create(store, _items(finished_model, 1))
    (item,) = await _claim(store, finished_model)
    assert await _complete(store, item)
    due_model = _model()
    due = await _create(store, _items(due_model, 1))
    (item,) = await _claim(store, due_model)
    assert await _retry(store, item)  # its next try was a second ago: due again
    # A batch of two models: on the first one request runs and one backs off
    # for 10 min; on the second one of two backs off for 20 min. The store
    # reads the models in id order, so the earlier try comes first.
    first_model, second_model = sorted([_model(), _model()])
    mixed = await _create(
        store, _items(first_model, 2, prefix="f") + _items(second_model, 2, prefix="s")
    )
    _, first_retry = await _claim(store, first_model, limit=2)
    first_at = datetime.now(UTC) + timedelta(minutes=10)
    assert await _retry(store, first_retry, when=first_at)
    (second_retry,) = await _claim(store, second_model, limit=1)
    assert await _retry(store, second_retry, when=datetime.now(UTC) + timedelta(minutes=20))

    activity = await store.batch_activity(
        [
            running["id"],
            paused,
            held,
            finished["id"],
            due["id"],
            mixed["id"],
            running["id"],
            "batch_missing",
        ]
    )

    # Each id once, whether or not it has an open request (or exists).
    assert set(activity) == {
        running["id"],
        paused,
        held,
        finished["id"],
        due["id"],
        mixed["id"],
        "batch_missing",
    }
    counts = activity[running["id"]]
    # Six requests: one running, one whose lease ran out, one backing off
    # after a 429 and three due.
    assert {key: counts[key] for key in ("running", "stalled", "queued", "deferred")} == {
        "running": 1,
        "stalled": 1,
        "queued": 4,
        "deferred": 1,
    }
    assert abs(counts["next_attempt_at"] - retry_at) < timedelta(seconds=1)
    assert counts["models"] == {model: {"queued": 4, "deferred": 1}}
    none_open = {
        "running": 0,
        "stalled": 0,
        "queued": 0,
        "deferred": 0,
        "next_attempt_at": None,
        "models": {},
    }
    # A retry already due waits like any queued request: neither deferred nor
    # giving a next try in the past.
    assert activity[due["id"]] == {
        **none_open,
        "queued": 1,
        "models": {due_model: {"queued": 1, "deferred": 0}},
    }
    # A batch paused for its owner, or being deleted, keeps its requests
    # queued: the counts are of the requests, not of the batch's state.
    assert activity[paused] == {
        **none_open,
        "queued": 2,
        "models": {model: {"queued": 2, "deferred": 0}},
    }
    assert activity[held] == {
        **none_open,
        "queued": 1,
        "models": {model: {"queued": 1, "deferred": 0}},
    }
    # The totals add up the models; the next try is the earliest of any model.
    counts = activity[mixed["id"]]
    assert {key: counts[key] for key in ("running", "stalled", "queued", "deferred")} == {
        "running": 1,
        "stalled": 0,
        "queued": 3,
        "deferred": 2,
    }
    assert abs(counts["next_attempt_at"] - first_at) < timedelta(seconds=1)
    assert counts["models"] == {
        first_model: {"queued": 1, "deferred": 1},
        second_model: {"queued": 2, "deferred": 1},
    }
    assert activity[finished["id"]] == none_open
    assert activity["batch_missing"] == none_open
    assert await store.batch_activity([]) == {}


async def test_item_diagnostics_page_a_batchs_requests_without_their_content(pool, store):
    _, running, retry_at = await _health_scene(pool, store)

    page, more = await store.item_diagnostics(running["id"], limit=10)

    assert not more
    assert [item["custom_id"] for item in page] == [f"a-{i}" for i in range(6)]
    assert "request" not in page[0] and "response" not in page[0]
    by_id = {item["custom_id"]: item for item in page}
    retried = next(item for item in page if item["error"] is not None)
    assert retried["status"] == "queued"
    assert retried["attempts"] == 1
    assert retried["error"] == {"code": "rate_limited", "message": "slow down", "status": 429}
    assert abs(retried["next_attempt_at"] - retry_at) < timedelta(seconds=1)
    claimed = [item for item in page if item["status"] == "running"]
    assert {item["claimed_by"] for item in claimed} == {"worker-1"}
    assert all(item["lease_expires_at"] is not None for item in claimed)
    assert by_id["a-5"]["status"] == "queued" and by_id["a-5"]["attempts"] == 0

    queued, more = await store.item_diagnostics(running["id"], status="queued", limit=2)
    assert len(queued) == 2 and more
    rest, more = await store.item_diagnostics(
        running["id"], status="queued", after=queued[-1]["id"], limit=2
    )
    assert len(rest) == 2 and not more
    assert {item["status"] for item in [*queued, *rest]} == {"queued"}


async def test_item_breakdown_counts_requests_by_status_and_every_attempt_by_outcome(pool, store):
    _, running, _ = await _health_scene(pool, store)

    breakdown = await store.item_breakdown(running["id"])

    assert breakdown["items"] == [
        {"status": "queued", "code": None, "items": 3, "attempts": 0},
        {"status": "running", "code": None, "items": 2, "attempts": 2},
        {"status": "queued", "code": "rate_limited", "items": 1, "attempts": 1},
    ]
    assert breakdown["attempts"] == [
        {"outcome": None, "code": None, "attempts": 2},
        {"outcome": "retry", "code": "rate_limited", "attempts": 1},
    ]


async def test_batch_summary_counts_cancelled_requests_as_done(store):
    model = _model()
    cancelled = await _create(store, _items(model, 3))
    (item,) = await _claim(store, model, limit=1)
    assert await _complete(store, item, cost=0.25)
    assert (await store.cancel_batch(cancelled["id"]))["status"] == "cancelled"
    await _create(store, _items(model, 2), user="bob")

    summary = {row["user_id"]: row for row in await store.batch_summary()}

    alice, bob = summary["alice"], summary["bob"]
    assert (alice["batches"], alice["active"], alice["requests"]) == (1, 0, 3)
    assert (alice["completed"], alice["failed"], alice["cancelled"]) == (1, 0, 2)
    assert alice["cost_usd"] == pytest.approx(0.25)
    assert (bob["batches"], bob["active"], bob["requests"]) == (1, 1, 2)
    assert (bob["completed"], bob["failed"], bob["cancelled"]) == (0, 0, 0)
    assert (alice["expired"], bob["expired"]) == (0, 0)


async def test_batch_summary_counts_expired_requests_apart_within_failed(pool, store):
    model = _model()
    overdue = await _create(store, _items(model, 3))
    (running,) = await _claim(store, model, limit=1)
    await _execute(
        pool,
        "UPDATE batch_jobs SET expires_at = now() - interval '1 second' WHERE id = $1",
        overdue["id"],
    )
    assert (await store.sweep(retention_days=7))["expired"] == 1
    assert await _complete(store, running)

    (alice,) = await store.batch_summary()

    # Failed includes the expired requests, as the batch's own counts do.
    assert (alice["requests"], alice["completed"], alice["failed"]) == (3, 1, 2)
    assert (alice["expired"], alice["cancelled"]) == (2, 0)


async def test_cached_input_is_counted_per_batch_and_left_unknown_for_older_ones(pool, store):
    model = _model()
    recorded = await _create(store, _items(model, 2))
    first, second = await _claim(store, model)
    assert await _complete(store, first, cached=4)
    assert await _complete(store, second)  # its usage said nothing about caching
    assert (await store.get_batch(recorded["id"]))["cache_read_tokens"] == 4

    # A batch stored before cache hits were recorded stays unknown, never a
    # partial count that would read as complete.
    older = await _create(store, _items(model, 1), user="bob")
    await _execute(
        pool, "UPDATE batch_jobs SET cache_read_tokens = NULL WHERE id = $1", older["id"]
    )
    (item,) = await _claim(store, model)
    assert await _complete(store, item, cached=3)
    assert (await store.get_batch(older["id"]))["cache_read_tokens"] is None

    summary = {row["user_id"]: row for row in await store.batch_summary()}

    alice, bob = summary["alice"], summary["bob"]
    assert (alice["prompt_tokens"], alice["cached_tokens"]) == (20, 4)
    assert alice["cache_unrecorded_batches"] == 0
    assert (bob["cached_tokens"], bob["cache_unrecorded_batches"]) == (0, 1)


async def test_a_claimed_item_carries_its_batchs_window(store):
    model = _model()
    batch = await _create(store, _items(model, 1), window=7200)

    (item,) = await _claim(store, model)

    assert item["expires_at"] == (await store.get_batch(batch["id"]))["expires_at"]
    assert item["expires_at"] is not None


async def test_item_contents_pages_requests_with_their_answers(store):
    model = _model()
    batch = await _create(store, _items(model, 3))
    (first,) = await _claim(store, model, limit=1)
    assert await _complete(store, first)

    page, more = await store.item_contents(batch["id"], limit=2, max_bytes=1 << 20)

    assert more
    assert [item["custom_id"] for item in page] == ["req-0", "req-1"]
    answered, waiting = page
    assert answered["request"]["messages"][0]["content"] == "q0 ✓"
    assert answered["response"] == {"id": f"chatcmpl-{first['id']}", "choices": []}
    assert (answered["status"], answered["status_code"]) == ("completed", 200)
    assert answered["completed_at"] is not None
    assert (waiting["status"], waiting["response"], waiting["error"]) == ("queued", None, None)
    rest, more = await store.item_contents(batch["id"], after=page[-1]["id"], max_bytes=1 << 20)
    assert [item["custom_id"] for item in rest] == ["req-2"]
    assert not more


async def _contents_batch(store: BatchStore, contents: list[str]) -> tuple[str, dict[str, Any]]:
    """A batch whose requests carry *contents*, its first item answered."""
    model = _model()
    items = _items(model, len(contents))
    for item, content in zip(items, contents, strict=True):
        item["request"]["messages"][0]["content"] = content
    batch = await _create(store, items)
    (first,) = await _claim(store, model, limit=1)
    assert await _complete(store, first)
    return batch["id"], first


async def _content_sizes(pool: Any, batch_id: str) -> list[tuple[int, int]]:
    """Each item's request, response and error: as stored (maybe compressed), and as text."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT COALESCE(pg_column_size(request), 0) + COALESCE(pg_column_size(response), 0)"
            " + COALESCE(pg_column_size(error), 0) AS stored,"
            " COALESCE(octet_length(request::text), 0)"
            " + COALESCE(octet_length(response::text), 0)"
            " + COALESCE(octet_length(error::text), 0) AS text"
            " FROM batch_items WHERE batch_id = $1 ORDER BY id",
            batch_id,
        )
    return [(int(row["stored"]), int(row["text"])) for row in rows]


async def _contents_page(
    pool: Any, batch_id: str, *, max_bytes: int, after: int = 0
) -> tuple[list[dict[str, Any]], bool, int]:
    """:meth:`BatchStore.item_contents`, and how many items its first read chose to render."""
    chosen: list[int] = []

    def _record(query: Any) -> None:
        if query.query == batch_store._CONTENT_PAGE_SQL:
            chosen.append(len(query.args[1]))

    async with pool.acquire() as conn:
        conn.add_query_logger(_record)
        try:
            page, more = await BatchStore(_OneConnection(conn)).item_contents(
                batch_id, after=after, limit=50, max_bytes=max_bytes
            )
            await asyncio.sleep(0)
        finally:
            conn.remove_query_logger(_record)
    return page, more, chosen[0]


async def test_item_contents_pages_by_the_size_of_requests_and_answers(pool, store):
    """By count alone a page could hold a hundred megabyte-sized requests and answers.

    Random text does not compress, so the first read, by stored size, makes the cut.
    """
    batch_id, first = await _contents_batch(store, [secrets.token_hex(1500) for _ in range(3)])
    sizes = await _content_sizes(pool, batch_id)
    budget = sizes[0][0] + sizes[1][0]
    # The text of both fits too, so the second read keeps what the first chose.
    assert sizes[0][1] + sizes[1][1] <= budget

    page, more, chosen = await _contents_page(pool, batch_id, max_bytes=budget)

    assert chosen == 2
    assert [item["custom_id"] for item in page] == ["req-0", "req-1"] and more
    assert page[0]["response"] == {"id": f"chatcmpl-{first['id']}", "choices": []}
    # One item at least, however large.
    page, more, _ = await _contents_page(pool, batch_id, after=page[-1]["id"], max_bytes=1)
    assert [item["custom_id"] for item in page] == ["req-2"] and not more


async def test_item_contents_cuts_compressed_content_by_its_text(pool, store):
    """Repeated text compresses: the first read chooses every item, the second makes the cut."""
    batch_id, _ = await _contents_batch(store, ["x" * 3000] * 3)
    sizes = await _content_sizes(pool, batch_id)
    budget = sizes[0][1] + sizes[1][1]
    assert sum(stored for stored, _ in sizes) <= budget

    page, more, chosen = await _contents_page(pool, batch_id, max_bytes=budget)

    assert chosen == 3
    assert [item["custom_id"] for item in page] == ["req-0", "req-1"] and more


async def test_batch_summary_and_labels_name_each_owner(pool, store):
    await _create(store, _items(_model(), 1))
    await _create(store, _items(_model(), 1), user="bob")
    await _execute(pool, "UPDATE users SET user_name = 'Alice A.' WHERE id = 'alice'")
    await _execute(pool, "UPDATE users SET login_name = 'bob-admin' WHERE id = 'bob'")

    summary = {row["user_id"]: row for row in await store.batch_summary()}
    labels = await store.user_labels(["alice", "bob", "alice", "no-such-user"])

    alice = {"user_name": "Alice A.", "email": "batch-store-alice@example.invalid"}
    bob = {"user_name": "bob-admin", "email": "batch-store-bob@example.invalid"}
    assert {k: summary["alice"][k] for k in ("user_name", "email")} == alice
    assert {k: summary["bob"][k] for k in ("user_name", "email")} == bob
    assert labels == {"alice": alice, "bob": bob}
    assert await store.user_labels([]) == {}


# -- retry failed ---------------------------------------------------------------


async def test_retryable_failed_items_selects_transient_failures_in_order(store):
    model = _model()
    created = await _create(store, _items(model, 4))
    done, timed_out, timed_out_again, invalid = await _claim(store, model)
    assert await _complete(store, done, cost=0.5)
    timeout = {"code": "timeout", "message": "slow", "status": 504}
    assert await _complete(store, timed_out, error=timeout)
    assert await _complete(store, timed_out_again, error=timeout)
    assert await _complete(
        store, invalid, error={"code": "invalid_request", "message": "bad", "status": 400}
    )

    items, skipped = await store.retryable_failed_items(
        created["id"], batch_store.RETRYABLE_ITEM_ERROR_CODES
    )

    assert [item["custom_id"] for item in items] == ["req-1", "req-2"]
    assert items[0]["request"] == {
        "model": model,
        "messages": [{"role": "user", "content": "q1 ✓"}],
    }
    assert skipped == 1


# -- schema ----------------------------------------------------------------------


async def test_a_corrupt_json_column_reads_as_none_not_an_exception():
    assert batch_store._load_json('{"ok": true}') == {"ok": True}
    assert batch_store._load_json(b"[1]") == [1]
    assert batch_store._load_json("{not json") is None
    assert batch_store._load_json({"already": "decoded"}) == {"already": "decoded"}
