"""Sealing file batches, and streaming result files without holding them in memory.

**Sealing.** Once every item of a file batch is final the store freezes its
final status (``pending_terminal_status``) and the batch enters ``sealing``. A
worker takes the batch's sealing lease (which bumps its ``seal_generation``),
renders the output and error files once from the immutable items with the
current renderer (:mod:`serving.batch.renderers`), keeping only each file's
size, SHA-256 and line count, and publishes those manifests together with the
final status in one transaction, guarded by the generation. A sealer that dies
leaves its lease to run out and the next one starts again with a newer
generation; inference never runs again, and a stale sealer cannot publish. A
file kind with no line gets no file (``output_file_id`` stays null when every
request failed); a batch whose input was invalid gets neither.

**Downloads.** A result file is rendered again on every download, in pages of
items, from the same items with the renderer version its manifest names, so the
bytes and their digest match the manifest whenever it is downloaded.

**Pages.** Sealing and every download read the items a page at a time, and a
page is bounded by the size of its items' stored JSON as well as by their
number (:data:`PAGE_BYTES`), so a batch of large results (embeddings lists of
megabytes) never has a page of them in memory at once. Only the items a file
holds are read. Each item is decoded and rendered on its own, and the work
yields to the event loop after about :data:`_YIELD_BYTES` of it: decoding and
encoding JSON is C code that holds the GIL, so a thread would not let the loop
run any sooner, but a pause between items does. While a
download runs it holds a read lease on the batch, renewed as it goes, which
defers the physical deletion a user's delete or the retention purge would
otherwise do. The lease is renewed by a task of its own, so a slow reader
keeps it, for at most :data:`MAX_DOWNLOAD_SECONDS`. Only a permanent user
deletion removes the rows under a running download; a download that finds its
data gone, its lease lost or its bytes off the manifest fails (the client sees
fewer bytes than ``Content-Length``) rather than end as if complete.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from collections import Counter
from typing import TYPE_CHECKING, Any

from serving.batch.renderers import (
    FINAL_ITEM_STATUSES,
    OUTPUT_STATUSES,
    RENDERER_VERSION,
    result_line,
)
from serving.storage.batch_file_store import new_file_id
from serving.storage.batch_store import load_request, load_response, terminal_event
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

logger = get_logger(__name__)

#: Items read per page while sealing or downloading ...
PAGE = 200
#: ... and the most of their stored JSON one page holds (one item at least).
PAGE_BYTES = 16 * 1024 * 1024
#: Rendering yields to the event loop after about this much JSON. Numbers take
#: the longest: this much of an embeddings result is 1 to 3 ms of work.
_YIELD_BYTES = 64 * 1024
#: A download sends what it has rendered once it holds this much.
_SEND_BYTES = 1024 * 1024
#: How long a download's read lease lasts without renewal.
READ_LEASE_SECONDS = 120
_RENEW_EVERY = 30.0
#: The longest one download may hold its lease.
MAX_DOWNLOAD_SECONDS = 2 * 3600
#: Downloads rendered from a batch's rows (result files, exports, stored
#: requests) one process serves at once, in all and per owner. Each renders on
#: the event loop and holds a page of up to :data:`PAGE_BYTES` while its client
#: reads. The counts are this process's own: a deployment of
#: several processes serves as many in each.
MAX_DOWNLOADS = 8
MAX_DOWNLOADS_PER_OWNER = 2
#: Uploads sent back as stored have slots of their own, so neither kind keeps
#: the other waiting. Each holds up to four chunks (4 MiB) rather than a page
#: of 16 MiB, so four times as many run in the same memory.
MAX_UPLOAD_DOWNLOADS = 4 * MAX_DOWNLOADS
MAX_UPLOAD_DOWNLOADS_PER_OWNER = 4 * MAX_DOWNLOADS_PER_OWNER
#: The ``Retry-After`` of a download refused for want of a free slot.
DOWNLOAD_RETRY_AFTER_SECONDS = 5
#: A download holding a slot whose client reads nothing of it for this long is
#: ended, which gives the slot back: a client that stops reading would
#: otherwise keep it until the stream cap (``STREAM_REQUEST_TIMEOUT_SECONDS``).
DOWNLOAD_SEND_TIMEOUT_SECONDS = 60.0
#: So is one whose client reads it, but more slowly than this many bytes a
#: second on average, once it is :data:`DOWNLOAD_RATE_GRACE_SECONDS` behind
#: that pace: taking a little now and then keeps clear of the send timeout, and
#: would keep the slot as long. Only time spent waiting on the client counts
#: (``serving.servers.streaming_response._Pace``). 16 KiB/s, about 130 kbit/s,
#: is far below a slow real link, which it never ends whatever the file's
#: size, and far above the 64 KiB a minute the send timeout alone asks of a
#: client. 0 turns it off.
DOWNLOAD_MIN_BYTES_PER_SECOND = 16 * 1024
DOWNLOAD_RATE_GRACE_SECONDS = 60.0

#: This process's rendered downloads, by owner (see :func:`hold_download`).
_downloads: Counter[str] = Counter()
#: This process's downloads of uploads, by owner.
_upload_downloads: Counter[str] = Counter()


class DownloadInterrupted(RuntimeError):
    """The rows a download was reading were removed under it (a permanent user deletion)."""


def hold_download(
    body: AsyncIterator[bytes], owner: str, *, upload: bool = False
) -> AsyncIterator[bytes] | None:
    """*body* holding one of this process's download slots, or None when none is free.

    *upload* takes one of the slots for uploads sent back as stored.

    The slot is given back when the body ends, fails or is closed, whichever
    comes first, so the response must close its body (``ClosingStreamingResponse``):
    a body never read holds its slot until then, or, should its response be
    dropped without being run, until the body is collected.
    """
    slots, most, most_per_owner = _downloads, MAX_DOWNLOADS, MAX_DOWNLOADS_PER_OWNER
    if upload:
        slots = _upload_downloads
        most, most_per_owner = MAX_UPLOAD_DOWNLOADS, MAX_UPLOAD_DOWNLOADS_PER_OWNER
    if sum(slots.values()) >= most or slots[owner] >= most_per_owner:
        return None
    slots[owner] += 1
    return _HeldDownload(body, owner, slots)


class _HeldDownload:
    """A download body that gives its slot back once, when it is over."""

    def __init__(self, body: AsyncIterator[bytes], owner: str, slots: Counter[str]) -> None:
        self._body = body
        self._owner: str | None = owner
        self._slots = slots

    def __aiter__(self) -> _HeldDownload:
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._body.__anext__()
        except BaseException:
            self._release()
            raise

    async def aclose(self) -> None:
        try:
            aclose = getattr(self._body, "aclose", None)
            if aclose is not None:
                await aclose()
        finally:
            self._release()

    def _release(self) -> None:
        owner, self._owner = self._owner, None
        if owner is None:
            return
        self._slots[owner] -= 1
        if self._slots[owner] <= 0:
            del self._slots[owner]

    def __del__(self) -> None:
        # A response built but never run neither reads nor closes its body:
        # its slot then comes back when the body is collected, instead of never.
        self._release()


def _statuses(kind: str) -> frozenset[str]:
    """The item statuses a file of *kind* holds lines for."""
    if kind == "output":
        return OUTPUT_STATUSES
    if kind == "error":
        return FINAL_ITEM_STATUSES - OUTPUT_STATUSES
    return FINAL_ITEM_STATUSES


class Pacer:
    """Yields to the event loop after about ``budget`` bytes of work.

    Each step counts ``each`` bytes more than the size it is given.
    """

    def __init__(self, budget: int, *, each: int = 0) -> None:
        self._budget = budget
        self._each = each
        self._since = 0

    async def step(self, size: int) -> None:
        """Count one piece of work of *size* bytes, and yield if the budget is used up."""
        self._since += size + self._each
        if self._since >= self._budget:
            self._since = 0
            await asyncio.sleep(0)


async def seal_file_batch(
    *, store: Any, batch: dict[str, Any], worker_id: str, lease_seconds: int
) -> dict[str, Any] | None:
    """Render a leased sealing batch's manifests and publish them; None when it lost the lease."""
    batch_id = batch["id"]
    generation = int(batch["seal_generation"])
    digests = {kind: hashlib.sha256() for kind in ("output", "error")}
    sizes = {"output": 0, "error": 0}
    lines = {"output": 0, "error": 0}
    after = 0
    last_renew = time.monotonic()
    pacer = Pacer(_YIELD_BYTES)
    while True:
        items, more = await store.result_page(
            batch_id, after=after, limit=PAGE, max_bytes=PAGE_BYTES
        )
        if not items:
            break
        for item in items:
            after = item["id"]
            kind = "output" if item.get("status") in OUTPUT_STATUSES else "error"
            line = result_line(load_response(item), RENDERER_VERSION)
            item.pop("response", None)  # rendered; not kept until the page ends
            digests[kind].update(line)
            sizes[kind] += len(line)
            lines[kind] += 1
            await pacer.step(int(item.get("bytes") or 0) + len(line))
        if time.monotonic() - last_renew > _RENEW_EVERY:
            last_renew = time.monotonic()
            if not await store.extend_batch_work(
                batch_id=batch_id, worker_id=worker_id, lease_seconds=lease_seconds, phase="sealing"
            ):
                return None
        if not more:
            break
    files = [
        {
            "id": new_file_id(),
            "kind": kind,
            "filename": f"{batch_id}_{kind}.jsonl",
            "bytes": sizes[kind],
            "sha256": digests[kind].hexdigest(),
            "line_count": lines[kind],
            "renderer_version": RENDERER_VERSION,
        }
        for kind in ("output", "error")
        if lines[kind]
    ]
    final = batch.get("pending_terminal_status") or "completed"
    sealed = await store.commit_seal(
        batch_id=batch_id,
        worker_id=worker_id,
        generation=generation,
        files=files,
        event=terminal_event(batch_id, final, api_surface=batch.get("api_surface")),
    )
    if sealed is not None:
        logger.info(
            "batch %s sealed as %s (%d output, %d error lines)",
            batch_id,
            final,
            lines["output"],
            lines["error"],
            extra={"event": "batch_sealed"},
        )
    return sealed


class LeaseKeeper:
    """Renews a download's read lease on its own schedule, however slowly the client reads.

    A client that stops reading suspends the response generator, so renewing
    between pages would let the lease lapse under a slow reader. This task
    renews every :data:`_RENEW_EVERY` seconds while the download is open, up to
    :data:`MAX_DOWNLOAD_SECONDS`; after that, or when a renewal finds the lease
    or its resource gone, :attr:`lost` is set and the download fails rather
    than end as if complete.
    """

    def __init__(self, store: Any, lease_id: str) -> None:
        self._store = store
        self._lease_id = lease_id
        self.lost = False
        self._task = asyncio.create_task(self._run(), name="batch_read_lease")

    async def _run(self) -> None:
        started = time.monotonic()
        while True:
            await asyncio.sleep(_RENEW_EVERY)
            if time.monotonic() - started > MAX_DOWNLOAD_SECONDS:
                self.lost = True
                return
            try:
                if not await self._store.renew_read_lease(
                    self._lease_id, ttl_seconds=READ_LEASE_SECONDS
                ):
                    self.lost = True
                    return
            except Exception:
                logger.warning("could not renew a batch read lease", exc_info=True)

    async def close(self) -> None:
        """Stop renewing and drop the lease."""
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        try:
            await self._store.drop_read_lease(self._lease_id)
        except Exception:
            logger.warning("could not drop a batch read lease", exc_info=True)


async def stream_lines(
    *,
    store: Any,
    batch_id: str,
    kind: str,
    version: int = RENDERER_VERSION,
    expected: dict[str, Any] | None = None,
) -> AsyncIterator[bytes]:
    """Yield the lines of one of a batch's result files, a page at a time.

    ``kind`` is ``output`` or ``error`` (a file batch's two files), or ``all``
    (every result, an inline batch's export). With
    ``expected`` (a manifest), the stream's size and digest are checked as it
    goes: more bytes than the manifest, or fewer or different ones at the end,
    fail the download instead of ending it as complete.

    Raises:
        DownloadInterrupted: The batch was removed under the download (its
            owner's erasure began), its read lease was lost, or the rendering
            does not match its manifest.
    """
    statuses = _statuses(kind)
    try:
        lease = await store.take_read_lease(batch_id=batch_id, ttl_seconds=READ_LEASE_SECONDS)
    except LookupError:
        raise DownloadInterrupted(batch_id) from None
    keeper = LeaseKeeper(store, lease)
    digest = hashlib.sha256()
    size = 0
    limit = int(expected["bytes"]) if expected is not None else None
    pacer = Pacer(_YIELD_BYTES)
    try:
        after = 0
        more = True
        while more:
            items, more = await store.result_page(
                batch_id, after=after, limit=PAGE, max_bytes=PAGE_BYTES, statuses=statuses
            )
            if keeper.lost:
                raise DownloadInterrupted(batch_id)
            if not items:
                break
            chunk = bytearray()
            for index, item in enumerate(items):
                after = item["id"]
                if item.get("status") not in statuses:
                    continue
                line = result_line(load_response(item), version)
                item.pop("response", None)  # rendered; not kept until the page ends
                chunk += line
                await pacer.step(int(item.get("bytes") or 0) + len(line))
                if len(chunk) < _SEND_BYTES and index + 1 < len(items):
                    continue
                digest.update(chunk)
                size += len(chunk)
                if limit is not None and size > limit:
                    _mismatch(batch_id, kind, size, digest, expected)
                    raise DownloadInterrupted(batch_id)
                yield bytes(chunk)
                chunk = bytearray()
            if chunk:
                digest.update(chunk)
                size += len(chunk)
                if limit is not None and size > limit:
                    _mismatch(batch_id, kind, size, digest, expected)
                    raise DownloadInterrupted(batch_id)
                yield bytes(chunk)
        if keeper.lost or not await store.batch_intact(batch_id):
            raise DownloadInterrupted(batch_id)
        if expected is not None and (size != limit or digest.hexdigest() != expected.get("sha256")):
            _mismatch(batch_id, kind, size, digest, expected)
            raise DownloadInterrupted(batch_id)
    finally:
        await keeper.close()


def _mismatch(batch_id: str, kind: str, size: int, digest: Any, expected: dict[str, Any]) -> None:
    logger.error(
        "batch %s %s file rendered %d bytes (%s), manifest says %s bytes (%s)",
        batch_id,
        kind,
        size,
        digest.hexdigest(),
        expected.get("bytes"),
        expected.get("sha256"),
        extra={"event": "batch_manifest_mismatch"},
    )


async def stream_upload(*, store: Any, file_store: Any, file_id: str) -> AsyncIterator[bytes]:
    """Yield an upload's stored bytes in order, under a read lease on the file.

    Raises:
        DownloadInterrupted: The bytes were removed under the download, or the
            lease was lost: the download fails rather than end short.
    """
    upload = await file_store.get_file(file_id, include_deleted=True)
    if upload is None:
        raise DownloadInterrupted(file_id)
    expected = int(upload.get("bytes") or 0)
    try:
        lease = await store.take_read_lease(file_id=file_id, ttl_seconds=READ_LEASE_SECONDS)
    except LookupError:
        raise DownloadInterrupted(file_id) from None
    keeper = LeaseKeeper(store, lease)
    size = 0
    try:
        after = -1
        while True:
            chunks = await file_store.read_chunks(file_id, after_seq=after, limit=4)
            if keeper.lost:
                raise DownloadInterrupted(file_id)
            if not chunks:
                break
            for seq, data in chunks:
                if seq != after + 1:
                    raise DownloadInterrupted(file_id)
                after = seq
                size += len(data)
                yield data
        if size != expected:
            raise DownloadInterrupted(file_id)
    finally:
        await keeper.close()


#: Item statuses whose requests "unfinished requests" exports: they never
#: produced a result (failed, expired before they ran, cancelled).
UNFINISHED_STATUSES = frozenset({"failed", "expired", "cancelled"})


async def stream_requests(
    *, store: Any, batch_id: str, url: str, statuses: frozenset[str] | None = None
) -> AsyncIterator[bytes]:
    """Yield a batch's stored requests as input lines, under a read lease on the batch.

    Each line is ``{"custom_id", "method": "POST", "url", "body"}`` -- the
    request as it was stored, ready to upload again -- in submission order;
    only the items in ``statuses`` when given.

    Raises:
        DownloadInterrupted: The batch was removed under the download (its
            owner's erasure began), or its read lease was lost.
    """
    try:
        lease = await store.take_read_lease(batch_id=batch_id, ttl_seconds=READ_LEASE_SECONDS)
    except LookupError:
        raise DownloadInterrupted(batch_id) from None
    keeper = LeaseKeeper(store, lease)
    pacer = Pacer(_YIELD_BYTES)
    try:
        after = 0
        more = True
        while more:
            page, more = await store.request_page(
                batch_id, statuses=statuses, after=after, limit=PAGE, max_bytes=PAGE_BYTES
            )
            if keeper.lost:
                raise DownloadInterrupted(batch_id)
            if not page:
                break
            # Sent every _SEND_BYTES, as stream_lines does, rather than the
            # page's lines kept until its end and then joined and encoded.
            chunk = bytearray()
            for index, item in enumerate(page):
                after = item["id"]
                line = (
                    json.dumps(
                        {
                            "custom_id": item["custom_id"],
                            "method": "POST",
                            "url": url,
                            "body": load_request(item).pop("request"),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                ).encode("utf-8")
                chunk += line
                await pacer.step(int(item.get("bytes") or 0) + len(line))
                if len(chunk) < _SEND_BYTES and index + 1 < len(page):
                    continue
                yield bytes(chunk)
                chunk = bytearray()
        if keeper.lost or not await store.batch_intact(batch_id):
            raise DownloadInterrupted(batch_id)
    finally:
        await keeper.close()
