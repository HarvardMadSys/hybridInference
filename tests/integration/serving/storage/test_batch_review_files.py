"""Independent storage-cap regression with pinned, deleted batch inputs."""

import hashlib
import uuid

import pytest
import pytest_asyncio

from serving.storage.batch_file_store import BatchFileQuotaExceeded, BatchFileStore
from serving.storage.batch_store import BatchStore
from tests.fixtures import batch_rows, postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def stores():
    pool = await postgres.create_pool(min_size=1, max_size=6)
    batches = BatchStore(pool)
    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE batch_jobs, batch_files, batch_read_leases CASCADE")
    try:
        yield batches, BatchFileStore(pool)
    finally:
        async with pool.acquire() as conn:
            await conn.execute("TRUNCATE batch_jobs, batch_files, batch_read_leases CASCADE")
        await pool.close()


async def upload(files, owner, data, limit):
    file_id = await files.create_upload(
        user_id=owner,
        filename="review.jsonl",
        purpose="batch",
        max_total_bytes=limit,
        max_uploads_per_hour=100,
    )
    try:
        await files.append_chunk(
            file_id=file_id,
            user_id=owner,
            seq=0,
            data=data,
            max_total_bytes=limit,
        )
        await files.finish_upload(
            file_id=file_id,
            user_id=owner,
            sha256=hashlib.sha256(data).hexdigest(),
            line_count=1,
            retention_seconds=3600,
            check_owner=False,
        )
    except Exception:
        await files.abort_upload(file_id)
        raise
    return file_id


@pytest.mark.parametrize("pin", ["validation", "download"])
async def test_deleted_but_pinned_upload_still_consumes_storage_quota(stores, pin):
    batches, files = stores
    owner = "review-file-owner"
    payload = b'{"model":"test"}\n'
    cap = len(payload)
    first = await upload(files, owner, payload, cap)
    if pin == "validation":
        await batches.create_batch(
            batch_id=f"batch_{uuid.uuid4().hex}",
            user_id=owner,
            key_hash=None,
            endpoint="/v1/chat/completions",
            model_ids=[],
            items=[],
            metadata=None,
            completion_window_seconds=3600,
            api_surface="openai_file",
            phase="validating",
            input_file_id=first,
        )
    else:
        await batches.take_read_lease(file_id=first, ttl_seconds=60)
    assert await files.delete_file(first, user_id=owner)
    await files.collect_garbage()
    assert await batch_rows.upload_exists(files, first), (
        "The first upload must remain physically pinned"
    )
    with pytest.raises(BatchFileQuotaExceeded):
        await upload(files, owner, payload, cap)


async def test_failed_uploads_count_against_the_hourly_limit(stores):
    """An aborted upload leaves no row, yet it was an upload: the limit counts it (L24)."""
    _batches, files = stores
    owner = f"review-rate-{uuid.uuid4().hex}"

    async def open_upload() -> str:
        return await files.create_upload(
            user_id=owner,
            filename="fails.jsonl",
            purpose="batch",
            max_total_bytes=10_000,
            max_uploads_per_hour=3,
        )

    for _ in range(3):
        await files.abort_upload(await open_upload())

    with pytest.raises(BatchFileQuotaExceeded) as refused:
        await open_upload()
    assert refused.value.kind == "uploads_per_hour"
    assert (await files.usage(owner))["uploads_last_hour"] == 3


async def test_a_deleted_batchs_result_files_are_hidden_with_it(stores):
    # Its rows are removed a slice at a time, or once a download lets go. Until
    # then its output and error files were still listed and served: a download
    # answered 200 with the file's length and ended after its headers.
    batches, files = stores
    owner = f"owner-{uuid.uuid4().hex[:8]}"
    model = f"m-{uuid.uuid4().hex[:6]}"
    created = await batches.create_batch(
        batch_id=f"batch_{uuid.uuid4().hex}",
        user_id=owner,
        key_hash=None,
        endpoint="/v1/chat/completions",
        model_ids=[model],
        items=[
            {
                "custom_id": "only",
                "model_id": model,
                "request": {"model": model, "messages": [{"role": "user", "content": "x"}]},
            }
        ],
        metadata=None,
        completion_window_seconds=3600,
        retention_seconds=3600,
        target="chat",
    )
    output_id, error_id = f"file-{uuid.uuid4().hex}", f"file-{uuid.uuid4().hex}"
    async with batches.pool.acquire() as conn:
        for file_id, kind in ((output_id, "output"), (error_id, "error")):
            await conn.execute(
                """
                INSERT INTO batch_files
                    (id, user_id, purpose, kind, filename, status, bytes, sha256,
                     line_count, batch_id, generation, renderer_version, ready_at)
                VALUES ($1, $2, 'batch_output', $3, $4, 'ready', 10, 'x', 1, $5, 1, 1, now())
                """,
                file_id,
                owner,
                kind,
                f"{kind}.jsonl",
                created["id"],
            )
        # A download is reading the batch, so its rows outlive the delete.
        await conn.execute(
            "UPDATE batch_jobs SET read_lease_until = now() + interval '1 minute' WHERE id = $1",
            created["id"],
        )
    assert await files.get_file(output_id, user_id=owner) is not None

    assert await batches.delete_batch(created["id"], user_id=owner) is True

    assert await files.get_file(output_id, user_id=owner) is None
    assert await files.get_file(error_id, user_id=owner) is None
    listed = {row["id"] for row in await files.list_files(user_id=owner, limit=100)}
    assert not listed & {output_id, error_id}
