"""The batch store's paged read API over rows in memory, for sealing and downloads that
read results a bounded page at a time.

They lived in ``tests/unit/serving/batch/test_batch_delivery_pages.py``, which other
test modules imported. Imported from a test module, the helpers loaded a second copy of
it; from here there is one.
"""

from __future__ import annotations

import json
from typing import Any


def _response(n: int) -> dict[str, Any]:
    return {"object": "list", "data": [{"index": n, "embedding": [n / 7] * 2000}]}


def _row(item_id: int, status: str) -> dict[str, Any]:
    response = _response(item_id) if status == "completed" else None
    return {
        "id": item_id,
        "custom_id": f"req-{item_id}",
        "status": status,
        "status_code": 200 if status == "completed" else None,
        "response": response,
        "error": None if status == "completed" else {"code": "timeout", "message": "slow"},
        "request_id": f"r{item_id}",
    }


class PagedStore:
    """The paged read API of the batch store, over rows in memory."""

    def __init__(self, statuses: list[str]) -> None:
        self.rows = [_row(i, status) for i, status in enumerate(statuses, start=1)]
        self.pages: list[dict[str, Any]] = []
        self.extended = 0

    async def result_page(self, batch_id, *, max_bytes, after=0, limit=200, statuses=None):
        self.pages.append({"max_bytes": max_bytes, "statuses": statuses, "limit": limit})
        rows = [
            r
            for r in self.rows
            if r["id"] > after and (statuses is None or r["status"] in statuses)
        ]
        page, total = [], 0
        for row in rows[:limit]:
            text = json.dumps(row["response"]) if row["response"] is not None else None
            size = len(text or "")
            if page and total + size > max_bytes:
                break
            raw = {k: v for k, v in row.items() if k != "response"}
            page.append({**raw, "response_text": text, "bytes": size})
            total += size
        return page, len(page) < len(rows)

    async def extend_batch_work(self, **_kwargs: Any) -> bool:
        self.extended += 1
        return True

    async def commit_seal(self, *, files, **_kwargs: Any) -> dict[str, Any]:
        self.files = files
        return {"files": files}

    async def take_read_lease(self, **_kwargs: Any) -> str:
        return "lease"

    async def renew_read_lease(self, lease_id: str, *, ttl_seconds: int) -> bool:
        return True

    async def drop_read_lease(self, lease_id: str) -> None:
        return None

    async def batch_intact(self, batch_id: str) -> bool:
        return True
