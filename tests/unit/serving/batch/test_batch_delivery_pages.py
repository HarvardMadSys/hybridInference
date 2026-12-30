"""Sealing and downloads read results a bounded page at a time and share the loop (H5).

A batch's results can be megabytes each (an embeddings list). Sealing and every
download read them in pages bounded by the size of their stored JSON, read only
the items the file holds, decode and render one item at a time, and give the
event loop a turn between items, so a page of large results never holds the
loop for the whole page. The stores here are stand-ins with the paged API.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import pytest

from serving.batch import delivery
from serving.batch.renderers import FINAL_ITEM_STATUSES, OUTPUT_STATUSES, result_line
from serving.storage import batch_store
from tests.fixtures.batch_pages import (
    PagedStore,
    _response,
)


def _expected(store: PagedStore, statuses: frozenset[str]) -> bytes:
    return b"".join(result_line(row) for row in store.rows if row["status"] in statuses)


async def _seal(store: PagedStore) -> dict[str, Any]:
    batch = {"id": "batch_1", "seal_generation": 1, "pending_terminal_status": "completed"}
    return await delivery.seal_file_batch(store=store, batch=batch, worker_id="w", lease_seconds=60)


@pytest.fixture
def ticks():
    """Count the turns the event loop gives other tasks while a test awaits."""
    state = {"n": 0}

    async def tick() -> None:
        while True:
            state["n"] += 1
            await asyncio.sleep(0)

    return state, tick


async def test_sealing_yields_to_the_loop_between_large_results(ticks, monkeypatch):
    monkeypatch.setattr(delivery, "_YIELD_BYTES", 1)
    state, tick = ticks
    store = PagedStore(["completed"] * 20)
    ticker = asyncio.create_task(tick())
    try:
        await asyncio.sleep(0)
        before = state["n"]
        await _seal(store)
        turns = state["n"] - before
    finally:
        ticker.cancel()

    # One page held all twenty; other tasks still ran between its items.
    assert len(store.pages) == 1
    assert turns >= 20


async def test_other_tasks_run_after_every_few_embeddings_results(ticks):
    """Numbers are slow to decode and encode, so little of them may go in one step."""
    state, tick = ticks
    store = PagedStore(["completed"] * 40)  # about 40 KiB of numbers each
    ticker = asyncio.create_task(tick())
    try:
        await asyncio.sleep(0)
        before = state["n"]
        await _seal(store)
        sealing = state["n"] - before
        before = state["n"]
        async for _ in delivery.stream_lines(store=store, batch_id="b", kind="output"):
            pass
        downloading = state["n"] - before
    finally:
        ticker.cancel()

    assert sealing >= 20
    assert downloading >= 20


async def test_sealed_manifests_match_what_a_download_renders(monkeypatch):
    monkeypatch.setattr(delivery, "PAGE_BYTES", 50_000)
    store = PagedStore(["completed", "failed", "completed", "expired", "completed", "cancelled"])
    sealed = await _seal(store)
    manifests = {spec["kind"]: spec for spec in sealed["files"]}

    for kind, statuses in (
        ("output", OUTPUT_STATUSES),
        ("error", FINAL_ITEM_STATUSES - OUTPUT_STATUSES),
    ):
        expected = _expected(store, statuses)
        manifest = manifests[kind]
        assert manifest["bytes"] == len(expected)
        assert manifest["sha256"] == hashlib.sha256(expected).hexdigest()
        body = b"".join(
            [
                part
                async for part in delivery.stream_lines(
                    store=store, batch_id="batch_1", kind=kind, expected=manifest
                )
            ]
        )
        assert body == expected


async def test_pages_are_bounded_by_bytes_and_read_only_the_files_items(monkeypatch):
    monkeypatch.setattr(delivery, "PAGE_BYTES", 50_000)
    store = PagedStore(["completed", "failed"] * 5)
    item_bytes = len(json.dumps(_response(1)))

    body = b"".join(
        [part async for part in delivery.stream_lines(store=store, batch_id="b", kind="error")]
    )

    assert body == _expected(store, FINAL_ITEM_STATUSES - OUTPUT_STATUSES)
    assert all(page["statuses"] == FINAL_ITEM_STATUSES - OUTPUT_STATUSES for page in store.pages)
    assert all(page["max_bytes"] == 50_000 for page in store.pages)

    store.pages.clear()
    output = b"".join(
        [part async for part in delivery.stream_lines(store=store, batch_id="b", kind="output")]
    )
    assert output == _expected(store, OUTPUT_STATUSES)
    # Several large results to a page, never all of them at once.
    per_page = 50_000 // item_bytes
    assert len(store.pages) == -(-5 // per_page)


def test_encoding_a_result_walks_it_for_nul_only_when_its_text_may_hold_one(monkeypatch):
    walked = []
    real = batch_store._contains_nul

    def contains_nul(value):
        walked.append(value)
        return real(value)

    monkeypatch.setattr(batch_store, "_contains_nul", contains_nul)

    plain = {"data": [0.5] * 10, "text": "no escape here"}
    assert batch_store._dump_json(plain) == json.dumps(plain)
    assert walked == []
    # A literal backslash-u0000 reads like the escape: walked, and stored as it is.
    lookalike = {"text": "\\u0000"}
    assert batch_store._dump_json(lookalike) == json.dumps(lookalike)
    assert walked[0] == lookalike
    # A real NUL still takes the envelope, and round-trips.
    nul = {"text": "a\x00b"}
    stored = batch_store._dump_json(nul)
    assert stored != json.dumps(nul)
    assert batch_store._load_json(stored) == nul
