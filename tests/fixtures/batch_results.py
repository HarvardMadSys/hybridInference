"""A batch's results read as the gateway reads them: a bounded page at a time.

The batch store hands out results only through ``BatchStore.result_page``, which
bounds a page by count and by size; the results route, the downloads and the
sealing all read through it, and so do the database tests that look at results.
"""

from __future__ import annotations

from typing import Any

from serving.storage.batch_store import BatchStore, load_response

# What the results route reads at once (``RESULTS_PAGE_BYTES``).
_PAGE_BYTES = 8 * 1024 * 1024


async def read_all(store: BatchStore, batch_id: str) -> list[dict[str, Any]]:
    """Every item of *batch_id* in submission order, whatever its status.

    Each is a ``result_page`` row with its response decoded (``load_response``).
    An unknown batch has none.
    """
    rows: list[dict[str, Any]] = []
    after = 0
    while True:
        page, more = await store.result_page(batch_id, max_bytes=_PAGE_BYTES, after=after)
        rows.extend(load_response(row) for row in page)
        if not more:
            return rows
        after = page[-1]["id"]
