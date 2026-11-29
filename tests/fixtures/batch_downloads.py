"""Batch and file stores that serve their downloads slowly, and the owner of the
batches they hold.

They lived in ``tests/unit/serving/servers/routers/test_batch_download_timeout.py``, which other test modules imported. Imported from a
test module, the helpers loaded a second copy of it; from here there is one.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

PAGES = 6


PAGE_DELAY = 0.1


OWNER = "alice"


def _item(item_id: int) -> dict[str, Any]:
    return {
        "id": item_id,
        "custom_id": f"req-{item_id}",
        "status": "completed",
        "status_code": 200,
        "response": {"object": "chat.completion", "n": item_id},
        "error": None,
        "request_id": f"r{item_id}",
        "request": {"model": "m", "messages": []},
    }


class SlowBatchStore:
    """A sealed inline batch whose items come one slow page at a time."""

    def __init__(self) -> None:
        self.items = [_item(i) for i in range(1, PAGES + 1)]

    async def get_batch(self, batch_id: str, *, user_id: str | None = None) -> dict[str, Any]:
        return {
            "id": batch_id,
            "user_id": OWNER,
            "status": "completed",
            "phase": "sealed",
            "schema_version": 2,
            "api_surface": "openai_inline",
            "target": "chat",
            "endpoint": "/v1/chat/completions",
            "request_count": PAGES,
            "created_at": datetime(2026, 11, 1, tzinfo=UTC),
        }

    async def take_read_lease(self, **_kwargs: Any) -> str:
        return "lease"

    async def renew_read_lease(self, lease_id: str, *, ttl_seconds: int) -> bool:
        return True

    async def drop_read_lease(self, lease_id: str) -> None:
        return None

    async def batch_intact(self, batch_id: str) -> bool:
        return True

    async def _page(self, after: int) -> tuple[list[dict[str, Any]], bool]:
        await asyncio.sleep(PAGE_DELAY)
        rest = [dict(item) for item in self.items if item["id"] > after]
        return rest[:1], len(rest) > 1

    async def result_page(self, batch_id: str, *, after: int = 0, **_kwargs: Any):
        return await self._page(after)

    async def request_page(self, batch_id: str, *, after: int = 0, **_kwargs: Any):
        return await self._page(after)


class SlowFileStore:
    """An upload whose chunks come one slow read at a time."""

    chunk = b'{"custom_id": "x"}\n'

    async def get_file(self, file_id: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "id": file_id,
            "user_id": OWNER,
            "kind": "upload",
            "status": "ready",
            "bytes": len(self.chunk) * PAGES,
            "filename": "in.jsonl",
            "sha256": None,
            "derived_from_file_id": None,
        }

    async def read_chunks(self, file_id: str, *, after_seq: int = -1, limit: int = 8):
        await asyncio.sleep(PAGE_DELAY)
        seq = after_seq + 1
        return [(seq, self.chunk)] if seq < PAGES else []
