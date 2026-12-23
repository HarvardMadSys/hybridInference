"""Admission steps the batch entry points share, in the order they must run.

Every create -- ``POST /v1/batches``, inline or from a file, for any target --
goes through the same sequence:

1. **Identity**: the full key and account checks, without the daily quota
   (``verify_batch_management_identity``). A revoked key or a suspended account
   is refused here, before anything else.
2. **Body**: read under ``BATCH_MAX_BODY_MB``.
3. **Idempotency** (optional ``Idempotency-Key`` header, our extension): a key
   the same owner already used for the same input method returns that batch
   when the request is the same (its digest: the normalized body, endpoint,
   metadata and, for a Messages batch, its ``anthropic-version``), answers 409
   when it differs and 410 when that
   batch was deleted. A key names one batch per account across the input
   methods: one already used for an inline batch answers 409 to a file
   create, and the reverse. A replay is decided **before** the role, quota and caps
   below, so an owner whose quota ran out or whose role was lowered can still
   learn what their earlier request created; it never changes the batch, and
   in particular never the key it runs under. The key is never part of the
   digest, so the owner's other keys replay it too. A caller who may not
   create, and whose key names none of its batches, has nothing to replay: it
   is refused before step 2, without uploading the body.
4. **Role, daily quota, feature switch** -- only for a request that creates.
   Without an ``Idempotency-Key``, the active-batch and hourly caps are
   checked here too, before the body is read (:func:`precheck_caps`).
5. **Validation** of the requests (:mod:`serving.batch.targets`).
6. **The create transaction**, under the owner's admission lock: the
   idempotency record checked again, for both input methods (a concurrent
   create with the same key returns the first one's batch, or 409 when the
   first used the other input method), the active-batch, hourly and
   queued-request caps, and the insert, together (:meth:`BatchStore.create_batch`).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request

from serving.storage.batch_store import (
    BatchInputUnavailable,
    BatchItemUnstorable,
    BatchLimitExceeded,
    BatchOwnerUnavailable,
    IdempotencyConflict,
    IdempotencyTombstoned,
)
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable

    from serving.batch.config import BatchConfig
    from serving.batch.schemas import BatchRequestItem

logger = get_logger(__name__)

IDEMPOTENCY_HEADER = "idempotency-key"
_MAX_IDEMPOTENCY_KEY = 255

#: Characters of requests a digest covers between two turns of the event loop.
_DIGEST_YIELD_CHARS = 1024 * 1024


def idempotency_key(request: Request) -> str | None:
    """The request's ``Idempotency-Key``, or None.

    Raises:
        HTTPException: 400 for an empty, over-long or non-printable key.
    """
    raw = request.headers.get(IDEMPOTENCY_HEADER)
    if raw is None:
        return None
    key = raw.strip()
    if not key or len(key) > _MAX_IDEMPOTENCY_KEY or not key.isprintable():
        raise HTTPException(
            400,
            f"Idempotency-Key must be 1 to {_MAX_IDEMPOTENCY_KEY} printable characters",
        )
    return key


def request_digest(surface: str, **parts: Any) -> str:
    """A digest of what a create request asks for (never of who asks)."""
    canonical = json.dumps(
        {"surface": surface, **parts}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def inline_request_digest(
    surface: str, requests: Iterable[BatchRequestItem], **parts: Any
) -> str:
    """:func:`request_digest` of an inline create, hashed one request at a time.

    The digest must equal the one-pass digest to the byte, or the keys already
    stored would answer a replay with 409. The event loop gets a turn after
    every :data:`_DIGEST_YIELD_CHARS`: the requests may be tens of megabytes.
    """
    encode = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode
    digest = hashlib.sha256()
    pending = 0
    fields = {"surface": surface, "requests": None, **parts}
    for position, name in enumerate(sorted(fields)):
        digest.update((b"," if position else b"{") + encode(name).encode() + b":")
        if name != "requests":
            digest.update(encode(fields[name]).encode())
            continue
        digest.update(b"[")
        for index, request in enumerate(requests):
            text = encode(request.model_dump(mode="json"))
            digest.update((b"," if index else b"") + text.encode())
            pending += len(text)
            if pending >= _DIGEST_YIELD_CHARS:
                pending = 0
                await asyncio.sleep(0)
        digest.update(b"]")
    digest.update(b"}")
    return digest.hexdigest()


async def find_replay(
    store: Any, *, owner: str, surface: str, key: str | None, digest: str
) -> dict[str, Any] | None:
    """The batch an idempotent replay returns, or None to go on creating.

    Raises:
        HTTPException: 409 when the key was used for a different request, 410
            when its batch was deleted.
    """
    if key is None:
        return None
    record = await store.find_idempotent(owner_id=owner, api_surface=surface, key=key)
    if record is None:
        return None
    if record["request_digest"] != digest:
        raise conflict_error()
    if record["deleted"]:
        raise gone_error()
    row = await store.get_batch(record["batch_id"], user_id=owner)
    if row is None:
        raise gone_error()
    return row


def conflict_error() -> HTTPException:
    """The 409 for an ``Idempotency-Key`` already used for a different request."""
    return HTTPException(
        409,
        "This Idempotency-Key was already used for a different request; use a new key",
    )


def gone_error() -> HTTPException:
    """The 410 for an ``Idempotency-Key`` whose batch was deleted."""
    return HTTPException(
        410,
        "The batch this Idempotency-Key created has been deleted; use a new key to create another",
    )


def declared_length_exceeds(request: Request, limit: int) -> bool:
    """Whether an ASCII decimal Content-Length exceeds *limit*, without parsing an integer.

    A valid decimal may exceed Python's integer conversion limit. Malformed
    values are left to the HTTP server; the caller still bounds streamed bytes.
    """
    declared = request.headers.get("content-length")
    if declared is None or not declared.isascii() or not declared.isdecimal():
        return False
    digits = declared.lstrip("0") or "0"
    maximum = str(limit)
    return (len(digits), digits) > (len(maximum), maximum)


async def read_body(request: Request, limit: int) -> bytearray:
    """Read the request body, refusing it with 413 once it passes ``limit`` bytes.

    A declared ``Content-Length`` over the limit is refused before anything is
    read; otherwise the stream is counted as it arrives, which also bounds a body
    sent without a length.
    """
    if declared_length_exceeds(request, limit):
        raise too_large(limit)
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise too_large(limit)
    return body


def too_large(limit: int) -> HTTPException:
    """The 413 for a batch body over the size limit."""
    return HTTPException(
        413,
        f"Request body exceeds the batch size limit of {limit // (1024 * 1024)} MiB; "
        "split the requests into several batches",
    )


def has_invalid_unicode(value: Any) -> bool:
    r"""Whether a decoded JSON value holds a string that is not valid Unicode.

    JSON allows escaped lone surrogates (a ``\u`` escape of U+D800); Python decodes them
    into strings that cannot be encoded, stored or rendered. Found anywhere --
    a key, a value, deep in a body -- the request is refused up front rather
    than failing later in the database or a result file.
    """
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            try:
                current.encode("utf-8")
            except UnicodeEncodeError:
                return True
        elif isinstance(current, dict):
            stack.extend(current.keys())
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return False


#: How many levels a create call's body, or one line of an input file, may nest
#: arrays and objects. No real request comes near: a request log row already
#: elides past 64 levels (``MAX_STORED_DEPTH``). Without a limit of its own a
#: request was refused wherever a recursive step first ran out of stack, which
#: depends on the interpreter (``json`` itself on Python 3.11, ``copy.deepcopy``
#: on the Messages path) and on how deep the caller's stack already is: the
#: validator, an inline create and the worker drew the line in different places.
#: This is well inside every one of them.
MAX_JSON_DEPTH = 128


def nests_too_deeply(value: Any, limit: int = MAX_JSON_DEPTH) -> bool:
    """Whether a decoded JSON value nests arrays and objects more than *limit* levels.

    The outermost array or object is level 1. The walk keeps its own stack, so
    it holds for any nesting ``json.loads`` accepted: two of them, containers
    and their depths, so that it makes no object the garbage collector tracks.
    A stack of ``(container, depth)`` pairs made one per container, which set
    the collector off over and over: 0.16 s for a list of a quarter of a
    million one-item lists, which this walks in 0.05 s.
    """
    containers = [value]
    depths = [1]
    while containers:
        current = containers.pop()
        depth = depths.pop()
        if isinstance(current, dict):
            children: Any = current.values()
        elif isinstance(current, list):
            children = current
        else:
            continue
        if depth > limit:
            return True
        for child in children:
            if isinstance(child, (dict, list)):
                containers.append(child)
                depths.append(depth + 1)
    return False


def reject_json_constant(name: str) -> Any:
    """``parse_constant`` refusing ``NaN`` and ``Infinity`` (not JSON; Postgres refuses them)."""
    raise ValueError(f"{name} is not valid JSON")


def finite_json_float(text: str) -> float:
    """Decode a JSON number without overflowing to an unstorable infinity."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("A JSON number is too large; use a finite number")
    return value


async def precheck_caps(store: Any, owner: str, config: BatchConfig) -> None:
    """Refuse early (before reading a large body) when the owner is at a batch cap.

    The cap on unfinished batches and the hourly one; the create transaction
    enforces both again, atomically.
    """
    active = await store.count_active_batches(owner)
    if active >= config.max_active_per_user:
        raise limit_error(
            BatchLimitExceeded("active_batches", limit=config.max_active_per_user, current=active)
        )
    try:
        await store.precheck_creates_per_hour(owner, config.max_creates_per_hour)
    except BatchLimitExceeded as exc:
        raise limit_error(exc) from None


def limit_error(exc: BatchLimitExceeded) -> HTTPException:
    """The 429 for a per-user cap."""
    if exc.kind == "active_batches":
        return HTTPException(
            429,
            f"Too many unfinished batches: at most {exc.limit} may be queued or running at "
            "once; wait for one to finish or cancel one",
        )
    if exc.kind == "batches_per_hour":
        # The cap frees a slot at a known time, so the answer says when.
        wait = None if exc.retry_after is None else max(1, math.ceil(exc.retry_after))
        return HTTPException(
            429,
            f"Too many batches created: at most {exc.limit} may be created in an hour; "
            + ("wait and try again" if wait is None else f"try again in {wait} seconds"),
            headers=None if wait is None else {"Retry-After": str(wait)},
        )
    return HTTPException(
        429,
        f"Too many unfinished batch requests: you have {exc.current} and this batch adds "
        f"{exc.requested}, over the limit of {exc.limit}; wait for some to finish",
    )


async def create(store: Any, **kwargs: Any) -> dict[str, Any]:
    """Run the create transaction, answering its refusals as HTTP errors."""
    owner = kwargs.get("user_id")
    try:
        return await store.create_batch(**kwargs)
    except BatchOwnerUnavailable:
        # Authentication succeeded before the body was validated, but the
        # account may have been suspended or hard-deleted before this
        # transaction locked it. Present the same answer as the auth path.
        raise HTTPException(401, "Invalid or expired API key") from None
    except BatchInputUnavailable as exc:
        # Deleted, expired or collected after the router's own check.
        raise HTTPException(400, f"File '{exc.file_id}' not found") from None
    except BatchLimitExceeded as exc:
        raise limit_error(exc) from None
    except IdempotencyConflict:
        raise conflict_error() from None
    except IdempotencyTombstoned:
        raise gone_error() from None
    except BatchItemUnstorable as exc:
        raise HTTPException(
            400, f"custom_id {exc.custom_id!r}: body is nested too deeply to store"
        ) from None
    except ValueError as exc:
        # The store refuses what it cannot hold (a repeated or unstorable
        # custom_id). Validation catches those first; this keeps a 400, with
        # static text, since a response never carries exception text.
        logger.warning("Batch store refused a batch: %s", exc, extra={"user_id": owner})
        raise HTTPException(
            400, "Invalid batch: a custom_id is repeated or holds a character that cannot be stored"
        ) from None


def wake_worker(services: Any) -> None:
    """Tell this process's worker a batch is waiting, so it need not wait for its next poll."""
    scheduler = getattr(services, "batch_scheduler", None)
    if scheduler is None:
        return
    try:
        scheduler.notify()
    except Exception:
        # The batch is stored either way and the worker polls; failing the create
        # now would only invite the caller to submit it twice.
        logger.warning("Could not wake the batch worker", exc_info=True)
