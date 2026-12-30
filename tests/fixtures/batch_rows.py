"""Whether a batch's or an upload's rows are still stored, behind what the stores hide.

A deleted batch or file reads as not found while a download still holds its rows;
the storage tests look past that.
"""

from __future__ import annotations

from typing import Any


async def batch_exists(store: Any, batch_id: str) -> bool:
    """Whether the batch's row is still stored (deleted-but-read ones included)."""
    async with store.pool.acquire() as conn:
        return bool(await conn.fetchval("SELECT TRUE FROM batch_jobs WHERE id = $1", batch_id))


async def upload_exists(files: Any, file_id: str) -> bool:
    """Whether an upload's bytes are still stored (deleted-but-pinned included)."""
    async with files._pool.acquire() as conn:
        return bool(
            await conn.fetchval(
                "SELECT TRUE FROM batch_files WHERE id = $1 AND kind = 'upload'", file_id
            )
        )
