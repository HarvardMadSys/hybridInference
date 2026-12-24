"""Persistence for batch inference (``/v1/batches``).

A batch is one row of ``batch_jobs`` plus one row of ``batch_items`` per
request; ``batch_model_limits`` holds the per-model concurrency caps an
administrator sets. Like :mod:`serving.storage.responses_store` this is a small,
self-contained store over the shared Postgres pool, outside the
``OperationalStore`` contract. Files (``batch_files``) live in
:mod:`serving.storage.batch_file_store` and webhooks in
:mod:`serving.storage.batch_webhook_store`; their tables are created here, with
the rest of the batch schema, so one migration orders every foreign key.

Every gateway process runs a worker (:mod:`serving.batch.scheduler`) that claims
items from here, so whatever coordinates the processes lives in SQL:

- **Kinds and phases.** A batch has an ``api_surface`` -- how its requests
  arrived: ``openai_inline`` (a ``requests`` array) or ``openai_file`` (an
  uploaded JSONL file); ``anthropic`` only on batches the retired Message
  Batches API stored -- a ``target`` (``chat``, ``completions``,
  ``embeddings``, ``messages``, ``responses``) and a ``schema_version``. A worker only touches
  the kinds it knows (:data:`SUPPORTED_JOB_KINDS`): the claim, the list of
  models with work and the sweep all share one predicate
  (``_CLAIMABLE_JOB``), so a batch a newer worker created is never run, settled
  or expired by an older one. Independently of its execution ``status`` a batch
  has a ``phase``: ``validating`` (an uploaded file is still being checked; its
  staged items are not claimable), ``runnable``, ``sealing`` (every item is
  final and its output files are being fixed) and ``sealed`` (its results are
  published and never change again).
- **Claims** for one model are serialized across processes by a
  transaction-scoped advisory lock keyed on the model, and count the model's
  live leases while holding it, so a model's cap holds deployment-wide. Users
  take turns first and batches second: the user claimed from least recently
  goes first, and splitting work into more batches does not earn a user more
  turns. A user's own running items are capped by the worker, per role
  (``serving.batch.scheduler``), not here; the worker passes how many more of
  a user's items it can run, and a claim hands it no more than that.
- **Leases**: a claimed item stays ``running`` until ``lease_expires_at``, which
  its worker keeps extending (:meth:`BatchStore.heartbeat`). The item of a
  worker that died is claimable again once its lease has run out, and that
  attempt counts.
- **Attempts**: every claim opens a ``batch_attempts`` row keyed by the item's
  ``attempt_seq``, which is never decremented and is the fencing token every
  worker write carries. An attempt records whether its upstream call began,
  what it was billed (observed at the handler's own billing point, never
  billed a second time here) and how it ended. An attempt whose worker
  vanished after dispatch has an **unknown** cost: it is counted, never taken
  for zero.
- **Guards**: a worker's write (complete, retry, release) applies only while
  the item is still running under that worker's claim and attempt, so a lost
  lease or a deleted batch makes it a no-op (``False``) instead of overwriting
  newer state. Recording an attempt twice changes nothing the second time.
- **Settling** (``_settle``) runs in the transaction of every item and batch
  transition: a ``cancelling``, ``failed`` or ``expired`` batch passes its
  verdict on to its queued items (and to running items whose lease ran out,
  which no worker can claim back), and a batch with no open item left is
  finalized. Inline (and legacy Anthropic) batches are sealed in that same transaction;
  a file batch freezes its final status in ``pending_terminal_status`` and
  enters ``sealing``, where a worker renders its output files and publishes
  them together with the final status. Neither expiry nor a cancel changes a
  batch once it is sealing. A late completion or retry never undoes a cancel.
- **Admission** for one user is serialized by a per-user advisory lock: the
  idempotency decision, the active-batch and queued-request caps and the
  insert happen in one transaction, so concurrent creates cannot pass a cap
  together.
- **Lock order**: claims, heartbeats and user deletes take model advisory locks
  in sorted order before row locks; a claim then locks the batches it serves
  in id order, and the users' ``batch_user_state`` rows in user id order.
  Admission takes the user admission lock before any row lock. Worker writes
  lock a batch before its item, and several batch rows in id order. No
  transaction reverses a shared lock order, so two transactions cannot wait on
  each other in a cycle.

The tables come from the schema migrations (:mod:`migrations`).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import msgspec

from serving.batch.renderers import FINISHED
from serving.storage.pools import SingleConnectionPool
from serving.storage.utils import like_escape
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Sequence

logger = get_logger(__name__)

#: Characters of encoded requests between two turns of the event loop.
_ENCODE_YIELD_CHARS = 1024 * 1024


@contextlib.contextmanager
def _sweep_step(step: str) -> Iterator[None]:
    """Log a step of :meth:`BatchStore.sweep` that fails, and go on with the next."""
    try:
        yield
    except Exception:
        logger.warning(
            "batch sweep: %s failed",
            step,
            extra={"event": "batch_sweep_step_failed"},
            exc_info=True,
        )


@contextlib.contextmanager
def _sweep_batch(batch_id: str, step: str, event: str) -> Iterator[None]:
    """Log a batch one step of :meth:`BatchStore.sweep` fails on, and go on with the next.

    A step takes its batches in the same order every sweep, so a batch that
    always fails would otherwise stop the step for every batch after it.
    """
    try:
        yield
    except Exception:
        logger.warning(
            "batch %s: %s failed; the next sweep tries it again",
            batch_id,
            step,
            extra={"event": event},
            exc_info=True,
        )


class BatchOwnerUnavailable(RuntimeError):
    """An authenticated batch owner is no longer allowed to create work."""

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        super().__init__(f"Batch owner {user_id!r} is not an active account.")


class BatchDeleteInProgress(RuntimeError):
    """A batch cannot be deleted while one of its upstream calls is live."""

    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id
        super().__init__(f"Batch {batch_id!r} still has a running request.")


class BatchInputUnavailable(RuntimeError):
    """A file batch's input upload is no longer available to create it from."""

    def __init__(self, file_id: str) -> None:
        self.file_id = file_id
        super().__init__(f"File {file_id!r} is not available.")


class BatchItemUnstorable(ValueError):
    """An item's request cannot be encoded for its JSONB column.

    ``json.dumps`` recurses once per level of nesting, so a request nested
    deeper than the interpreter allows raises ``RecursionError`` there. This
    names the item (and its input line, for a file batch) so admission can
    refuse that request instead of failing with an unexpected exception.
    """

    def __init__(self, custom_id: str, line_no: int | None) -> None:
        self.custom_id = custom_id
        self.line_no = line_no
        super().__init__(f"The request of {custom_id!r} is nested too deeply to store.")


class BatchLimitExceeded(RuntimeError):
    """Admission refused: a per-user cap would be exceeded.

    ``kind`` is ``active_batches``, ``queued_requests`` or ``batches_per_hour``;
    ``limit`` the cap and ``current`` what the user already holds.
    ``retry_after`` is the seconds until the cap admits another, where that is
    known (``batches_per_hour``), else None.
    """

    def __init__(
        self,
        kind: str,
        *,
        limit: int,
        current: int,
        requested: int = 0,
        retry_after: float | None = None,
    ) -> None:
        self.kind = kind
        self.limit = limit
        self.current = current
        self.requested = requested
        self.retry_after = retry_after
        super().__init__(f"{kind}: {current} + {requested} exceeds {limit}")


class IdempotencyConflict(RuntimeError):
    """An ``Idempotency-Key`` was reused with a different request."""

    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id
        super().__init__("Idempotency-Key reused with a different request")


class IdempotencyTombstoned(RuntimeError):
    """The batch an ``Idempotency-Key`` created has since been deleted."""

    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id
        super().__init__("The batch this Idempotency-Key created was deleted")


# -- batch kinds ----------------------------------------------------------------

#: How a batch's requests arrived. The values keep the names they were first
#: stored under; they are internal and never shown as separate APIs.
SURFACE_OPENAI_INLINE = "openai_inline"
SURFACE_OPENAI_FILE = "openai_file"
#: Batches the retired Message Batches API (``/v1/messages/batches``) stored.
#: Nothing creates one any more; they are still run, read and purged.
SURFACE_ANTHROPIC = "anthropic"
#: The ``/v1/batches`` input methods, which share one ``Idempotency-Key``
#: namespace per account: a key names at most one batch across them.
_KEY_SHARING_SURFACES = (SURFACE_OPENAI_INLINE, SURFACE_OPENAI_FILE)

TARGET_CHAT = "chat"
#: OpenAI's text completions (``/v1/completions``): the prompt goes to the
#: engine untemplated (``serving.protocols.text_completions``).
TARGET_COMPLETIONS = "completions"
TARGET_EMBEDDINGS = "embeddings"
TARGET_MESSAGES = "messages"

#: ``paused_reason`` of the batches of an owner whose organization is suspended.
#: The worker sets it, and a restore of the organization lifts the pauses that
#: carry it (``clear_user_batch_pauses``).
PAUSE_ORGANIZATION_SUSPENDED = "organization_suspended"
#: How long such a pause lasts when no restore lifts it: the key is checked
#: again after it. Short, because a restore can miss a pause: its second step
#: can fail, and a worker that read the status just before the restore writes
#: its pause just after. Either costs this much at most.
ORGANIZATION_PAUSE_SECONDS = 300.0
TARGET_RESPONSES = "responses"

#: Version 1: batches stored before surfaces and phases existed (every one an
#: inline chat batch). Version 2: everything this code stores.
SCHEMA_VERSION = 2

#: The (surface, target) pairs this worker can run, at :data:`SCHEMA_VERSION`
#: or below. Claims, the list of models with work and every sweep step are
#: restricted to them. Messages and text completions through ``/v1/batches``
#: (inline or from a file) are pairs a worker of an earlier version does not
#: list, so during a rolling upgrade only this version runs, validates, seals or
#: expires them.
SUPPORTED_JOB_KINDS: frozenset[tuple[str, str]] = frozenset(
    {
        (SURFACE_OPENAI_INLINE, TARGET_CHAT),
        (SURFACE_OPENAI_INLINE, TARGET_COMPLETIONS),
        (SURFACE_OPENAI_INLINE, TARGET_EMBEDDINGS),
        (SURFACE_OPENAI_INLINE, TARGET_RESPONSES),
        (SURFACE_OPENAI_INLINE, TARGET_MESSAGES),
        (SURFACE_OPENAI_FILE, TARGET_CHAT),
        (SURFACE_OPENAI_FILE, TARGET_COMPLETIONS),
        (SURFACE_OPENAI_FILE, TARGET_EMBEDDINGS),
        (SURFACE_OPENAI_FILE, TARGET_RESPONSES),
        (SURFACE_OPENAI_FILE, TARGET_MESSAGES),
        (SURFACE_ANTHROPIC, TARGET_MESSAGES),
    }
)

PHASE_VALIDATING = "validating"
PHASE_RUNNABLE = "runnable"
PHASE_SEALING = "sealing"
PHASE_SEALED = "sealed"

#: A batch in one of these statuses is finished: its status never changes again
#: (items already running when it expired or failed may still finish).
TERMINAL_BATCH_STATUSES: frozenset[str] = frozenset({"completed", "failed", "expired", "cancelled"})
#: Batches in these statuses count toward a user's cap on active batches.
ACTIVE_BATCH_STATUSES: frozenset[str] = frozenset({"validating", "in_progress", "cancelling"})

#: Item error codes that may pass when the request is sent again. The rest
#: (``invalid_request``, ``forbidden``, ``model_not_found``, ``batch_failed``,
#: ``batch_expired``) would fail the same way, or never ran at all.
#: ``model_queued`` is a request whose model was still waiting for capacity
#: upstream when the batch's window closed.
RETRYABLE_ITEM_ERROR_CODES: frozenset[str] = frozenset(
    {"timeout", "upstream_error", "service_unavailable", "model_queued", "rate_limited"}
)

#: How long an idempotency record outlives the batch's end (or its deletion).
IDEMPOTENCY_RETENTION_SECONDS = 24 * 3600

# Two-key advisory locks. Each class plus ``hashtext(<key>)``: claims for one
# model, a user's admission. Two keys sharing a hash merely
# serialize. The two-key space is separate from the one-key space the other
# locks in this layer use.
_CLAIM_LOCK_CLASS = 0x42415443  # ASCII "BATC"
_USER_ADMISSION_LOCK_CLASS = 0x42415541  # "BAUA"
_CLAIM_LOCK_SQL = "SELECT pg_advisory_xact_lock($1, hashtext($2))"
# The batches a user ($1) created in the last hour, over the (user_id,
# created_at) index, and the seconds until fewer than the cap ($2) remain:
# until the batch whose aging out brings the count under the cap is an hour old.
_CREATED_LAST_HOUR_SQL = """
    SELECT count(*) AS created,
           EXTRACT(EPOCH FROM (array_agg(created_at ORDER BY created_at))
                   [GREATEST(count(*) - $2 + 1, 1)] + interval '1 hour' - now()) AS wait
    FROM batch_jobs
    WHERE user_id = $1 AND created_at > now() - interval '1 hour'
"""

# Retention purges at most this many batches per sweep, one per statement: a
# batch can hold tens of thousands of items, and the next sweep continues.
_PURGE_LIMIT = 100

# Batches whose result count (see BatchStore.result_budget_spent) a process
# keeps; one it has forgotten is read again from its rows.
_RESULT_BYTES_TRACKED = 4096

# How every failure a batch's spent result budget causes begins (the store's,
# for a response that did not fit, and the scheduler's, for a request it then
# did not run). The response that did not fit was never stored, so these
# failures are the only lasting record that the budget was spent.
RESULT_BUDGET_SPENT_MESSAGE = "The batch's responses reached their storage limit of {budget} bytes"
_RESULT_BUDGET_SPENT_PATTERN = (
    RESULT_BUDGET_SPENT_MESSAGE.split("{", 1)[0].replace("%", r"\%").replace("_", r"\_") + "%"
)


class _ResultCount(NamedTuple):
    """A batch's result budget as committed: what its stored responses take up, and whether spent.

    *spent* is set once a response that did not fit has had its failure
    committed. It is not derived from *stored*: that response was never
    stored, so no sum of the stored ones gives it back.
    """

    stored: int
    spent: bool


class _BudgetTurn:
    """One batch's turn at its result budget in this process, and who holds or awaits it."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


# Items an erasure, a purge or a deletion deletes per statement, each with its
# attempts and result (see BatchStore.delete_user_batches).
_ERASE_ITEMS_PER_STATEMENT = 500

# How long a deletion goes on deleting the batch's items before it answers; the
# sweep purges what is left (see BatchStore._delete_marked).
_DELETE_INLINE_SECONDS = 5.0

# One slice of batch ``$1``'s items: ``$2`` of them, cascading to their attempts.
_DELETE_ITEM_SLICE_SQL = (
    "DELETE FROM batch_items WHERE id IN ("
    "SELECT id FROM batch_items WHERE batch_id = $1 ORDER BY id LIMIT $2)"
)

# JSONB rejects U+0000 even when it appears as a JSON ``\u0000`` escape. Values
# that contain one are therefore stored as a two-element JSON array carrying a
# marker and base64 of the original JSON text. All persisted batch payloads are
# objects, so the array cannot collide with their ordinary JSONB shape. The
# helper also escapes an exact envelope-shaped array if called outside that
# narrower storage contract.
_JSON_ENVELOPE_MARKER = "hybridinference:batch-json:v1"


def _supported_kinds_sql(
    alias: str, kinds: frozenset[tuple[str, str]] = SUPPORTED_JOB_KINDS
) -> str:
    """SQL matching the batches this worker supports (``alias`` is the jobs alias)."""
    pairs = ", ".join(f"('{surface}', '{target}')" for surface, target in sorted(kinds))
    return f"({alias}.schema_version <= {SCHEMA_VERSION} AND ({alias}.api_surface, {alias}.target) IN ({pairs}))"


def display_status_sql(alias: str) -> str:
    """A batch's status as the API and the console show it, as SQL (``alias``: the jobs alias).

    The twin of ``serving.batch.renderers.display_status``, so filtering on a
    status matches exactly the batches listed with it: a file batch is
    ``validating`` until its input is checked, ``finalizing`` (or
    ``cancelling``) while its result files are sealed, and shows its final
    status only once they are published; any other batch shows its status,
    except ``in_progress`` while requests run after it expired or failed.
    """
    return f"""(CASE
        WHEN {alias}.api_surface <> '{SURFACE_OPENAI_FILE}' THEN
            CASE WHEN {alias}.phase = '{PHASE_RUNNABLE}' AND {alias}.schema_version >= 2
                      AND {alias}.status IN ('expired', 'failed')
                 THEN 'in_progress' ELSE {alias}.status END
        WHEN {alias}.phase = '{PHASE_VALIDATING}' THEN
            CASE WHEN {alias}.status = 'cancelling' THEN 'cancelling' ELSE 'validating' END
        WHEN {alias}.phase = '{PHASE_SEALING}' THEN
            CASE WHEN {alias}.pending_terminal_status = 'cancelled'
                 THEN 'cancelling' ELSE 'finalizing' END
        WHEN {alias}.phase = '{PHASE_SEALED}' THEN {alias}.status
        WHEN {alias}.status IN ('expired', 'failed') THEN 'in_progress'
        ELSE {alias}.status
    END)"""


def display_category_sql(alias: str) -> str:
    """The console's category of a batch, as SQL: the twin of ``renderers.display_category``.

    ``processing``, ``completed`` (every request succeeded), ``issues``
    (failed, expired, or completed with an unsuccessful request) or
    ``cancelled``, from :func:`display_status_sql`.
    """
    status = display_status_sql(alias)
    return f"""(CASE
        WHEN {status} IN ('validating', 'in_progress', 'finalizing', 'cancelling')
            THEN 'processing'
        WHEN {status} = 'cancelled' THEN 'cancelled'
        WHEN {status} = 'completed'
             AND COALESCE({alias}.failed_count, 0) = 0
             AND COALESCE({alias}.cancelled_count, 0) = 0
             AND COALESCE({alias}.completed_count, 0) >= COALESCE({alias}.request_count, 0)
            THEN 'completed'
        ELSE 'issues'
    END)"""


#: A batch held back for its owner (``pause_user_batches``): one that would
#: run but for its pause. Over ``batch_jobs AS j``.
_PAUSED_JOB_SQL = "(j.status IN ('validating', 'in_progress') AND j.paused_until > now())"


def _claimable_job_sql(alias: str) -> str:
    """The one predicate for a batch whose items may be claimed now."""
    return (
        f"({alias}.phase = 'runnable' "
        f"AND {alias}.status IN ('validating', 'in_progress') "
        f"AND ({alias}.paused_until IS NULL OR {alias}.paused_until <= now()) "
        # A null expires_at is a batch with no window: it never expires.
        f"AND ({alias}.expires_at IS NULL OR {alias}.expires_at > now()) "
        f"AND {alias}.delete_requested_at IS NULL "
        f"AND {_supported_kinds_sql(alias)})"
    )


_BATCH_COLUMNS = (
    "id, user_id, key_hash, endpoint, status, model_ids, request_count, completed_count, "
    "failed_count, metadata, error, cost_usd, created_at, in_progress_at, completed_at, "
    "failed_at, expired_at, cancelling_at, cancelled_at, expires_at, paused_until, "
    "api_surface, target, schema_version, protocol_profile, phase, pending_terminal_status, "
    "validation_error, input_file_id, output_file_id, error_file_id, results_expires_at, "
    "finalizing_at, sealed_at, cancelled_count, expired_count, prompt_tokens, "
    "completion_tokens, cache_read_tokens, unknown_cost_count, idempotency_key, "
    "display_name, description, "
    "created_via, console_spec, paused_reason"
)

# Pages of results, and of stored requests, bounded by size as well as count:
# a result may be megabytes (an embeddings list), and a page of them must
# never reach the gateway whole. First the stored size of each candidate --
# read from the row without reading the value, so it is cheap, but only an
# estimate (a value may be compressed) -- chooses which items to fetch ($2
# the item after which to start, $3 the statuses to keep or NULL, $4 how many
# to look at). Then the chosen ones ($2) are rendered as text once each,
# measured, and cut by the database where their total passes the byte budget
# ($3), so only what fits is sent. The first one is always sent, however
# large. The innermost subquery has a LIMIT, so it is never merged into the
# ones above it: each value is rendered once, not once more for its size.
#
# The budget bounds what reaches the gateway, not the database's work for a
# page: compressible JSON can be stored at a small fraction of its text, so
# the first read may choose up to the page's count ($4) of values whose text is
# many times the budget, and the database renders every chosen one before it
# cuts them.
_RESULT_SIZES_SQL = """
    SELECT id,
           COALESCE(pg_column_size(response), 0) + COALESCE(pg_column_size(error), 0) AS stored
    FROM batch_items
    WHERE batch_id = $1 AND id > $2 AND ($3::text[] IS NULL OR status = ANY($3::text[]))
    ORDER BY id
    LIMIT $4
"""
_RESULT_PAGE_SQL = """
    SELECT page.id, page.custom_id, page.status, page.status_code, page.response, page.error,
           page.prompt_tokens, page.completion_tokens, page.cost_usd, page.request_id,
           page.completed_at, page.usage, page.cost_status, page.attempts, page.model_id,
           page.bytes
    FROM (
        SELECT sized.*,
               sum(sized.bytes) OVER (ORDER BY sized.id) AS running,
               row_number() OVER (ORDER BY sized.id) AS position
        FROM (
            SELECT rendered.*,
                   COALESCE(octet_length(rendered.response), 0)
                   + COALESCE(octet_length(rendered.error), 0) AS bytes
            FROM (
                SELECT id, custom_id, status, status_code, response::text AS response,
                       error::text AS error, prompt_tokens, completion_tokens, cost_usd,
                       request_id, completed_at, usage::text AS usage, cost_status, attempts,
                       model_id
                FROM batch_items
                WHERE batch_id = $1 AND id = ANY($2::bigint[])
                ORDER BY id
                LIMIT $4
            ) AS rendered
        ) AS sized
    ) AS page
    WHERE page.running <= $3 OR page.position = 1
    ORDER BY page.id
"""
_REQUEST_SIZES_SQL = """
    SELECT id, pg_column_size(request) AS stored
    FROM batch_items
    WHERE batch_id = $1 AND id > $2 AND ($3::text[] IS NULL OR status = ANY($3::text[]))
    ORDER BY id
    LIMIT $4
"""
_REQUEST_PAGE_SQL = """
    SELECT page.id, page.custom_id, page.request, page.status, page.bytes
    FROM (
        SELECT sized.*,
               sum(sized.bytes) OVER (ORDER BY sized.id) AS running,
               row_number() OVER (ORDER BY sized.id) AS position
        FROM (
            SELECT rendered.*, octet_length(rendered.request) AS bytes
            FROM (
                SELECT id, custom_id, request::text AS request, status
                FROM batch_items
                WHERE batch_id = $1 AND id = ANY($2::bigint[])
                ORDER BY id
                LIMIT $4
            ) AS rendered
        ) AS sized
    ) AS page
    WHERE page.running <= $3 OR page.position = 1
    ORDER BY page.id
"""
# A page of items with what was sent and answered, for administrators, bounded
# the same way over the request, the response and the error together.
_CONTENT_SIZES_SQL = """
    SELECT id,
           COALESCE(pg_column_size(request), 0) + COALESCE(pg_column_size(response), 0)
           + COALESCE(pg_column_size(error), 0) AS stored
    FROM batch_items
    WHERE batch_id = $1 AND id > $2 AND ($3::text[] IS NULL OR status = ANY($3::text[]))
    ORDER BY id
    LIMIT $4
"""
_CONTENT_PAGE_SQL = """
    SELECT page.id, page.custom_id, page.model_id, page.status, page.status_code,
           page.attempts, page.request, page.response, page.error, page.prompt_tokens,
           page.completion_tokens, page.completed_at, page.bytes
    FROM (
        SELECT sized.*,
               sum(sized.bytes) OVER (ORDER BY sized.id) AS running,
               row_number() OVER (ORDER BY sized.id) AS position
        FROM (
            SELECT rendered.*,
                   COALESCE(octet_length(rendered.request), 0)
                   + COALESCE(octet_length(rendered.response), 0)
                   + COALESCE(octet_length(rendered.error), 0) AS bytes
            FROM (
                SELECT id, custom_id, model_id, status, status_code, attempts,
                       request::text AS request, response::text AS response,
                       error::text AS error, prompt_tokens, completion_tokens, completed_at
                FROM batch_items
                WHERE batch_id = $1 AND id = ANY($2::bigint[])
                ORDER BY id
                LIMIT $4
            ) AS rendered
        ) AS sized
    ) AS page
    WHERE page.running <= $3 OR page.position = 1
    ORDER BY page.id
"""
# Stored JSON an administrator's page or a retry decodes between two yields to
# the loop.
_CONTENT_YIELD_BYTES = 1024 * 1024
# Filled by COPY in this order; every other column takes its default, and
# ``id`` follows the order the rows arrive in.
_ITEM_COPY_COLUMNS = ("batch_id", "custom_id", "model_id", "request", "line_no")
_FAILED_ITEM_COPY_COLUMNS = (
    "batch_id",
    "custom_id",
    "model_id",
    "request",
    "line_no",
    "status",
    "error",
    "status_code",
    "completed_at",
)

# Candidates for one claim: the claimable batches that hold the model, each
# contributing its claimable items in id order. Users take turns first (the
# user served least recently first, by ``claim_seq``), then their batches
# (interleaved, the one served least recently first), so splitting the same
# work into more batches earns no extra turns. A user the claimant names a
# room for ($3 the user ids, $4 the room of each) gets at most that many
# items, and none at a room of 0: the claimant's own count of the user's
# running cap. Anyone else may get up to the claim's limit ($2). Items the
# claimant names as its own running ones ($5) are never candidates, even with
# their lease run out. Batches of the targets the claimant leaves out ($6) are
# skipped. Read without locks; the claim re-checks.
_CLAIM_CANDIDATES_SQL = f"""
    WITH rooms AS (
        SELECT t.user_id, t.room FROM unnest($3::text[], $4::int[]) AS t(user_id, room)
    ),
    jobs AS (
        SELECT j.id, j.user_id, j.claim_seq, j.created_at, s.claim_seq AS user_seq,
               LEAST($2, COALESCE(r.room, $2)) AS user_room
        FROM batch_jobs AS j
        LEFT JOIN batch_user_state AS s ON s.user_id = j.user_id
        LEFT JOIN rooms AS r ON r.user_id = j.user_id
        WHERE {_claimable_job_sql("j")}
          AND j.model_ids ? $1
          AND COALESCE(r.room, $2) > 0
          AND j.target <> ALL($6::text[])
    ),
    candidates AS (
        SELECT jobs.user_id, jobs.user_seq, jobs.user_room, jobs.id AS batch_id, i.id,
               jobs.claim_seq, jobs.created_at,
               row_number() OVER (PARTITION BY jobs.id ORDER BY i.id) AS batch_pos
        FROM jobs
        CROSS JOIN LATERAL (
            SELECT bi.id
            FROM batch_items AS bi
            WHERE bi.batch_id = jobs.id
              AND bi.model_id = $1
              AND bi.status IN ('queued', 'running')
              AND (
                  (bi.status = 'queued'
                   AND (bi.next_attempt_at IS NULL OR bi.next_attempt_at <= now()))
                  OR (bi.status = 'running' AND bi.lease_expires_at <= now())
              )
              AND bi.id <> ALL($5::bigint[])
            ORDER BY bi.id
            LIMIT jobs.user_room
        ) AS i
    ),
    ranked AS (
        SELECT c.*,
               row_number() OVER (
                   PARTITION BY c.user_id
                   ORDER BY c.batch_pos, c.claim_seq ASC NULLS FIRST, c.created_at, c.batch_id
               ) AS user_pos
        FROM candidates AS c
    )
    SELECT r.id, r.batch_id, r.user_id
    FROM ranked AS r
    WHERE r.user_pos <= r.user_room
    ORDER BY r.user_pos, r.user_seq ASC NULLS FIRST, r.user_id, r.batch_pos, r.id
    LIMIT $2
"""

# Locks the candidates' batches in id order, keeping those still claimable.
_CLAIM_LOCK_BATCHES_SQL = f"""
    SELECT j.id, j.user_id, j.key_hash, j.api_surface, j.target, j.protocol_profile,
           j.expires_at
    FROM batch_jobs AS j
    WHERE j.id = ANY($1::text[])
      AND {_claimable_job_sql("j")}
    ORDER BY j.id
    FOR NO KEY UPDATE
"""

# Items about to be claimed back from a worker whose lease ran out: their open
# attempt is abandoned.
_CLAIM_EXPIRED_SQL = """
    SELECT id, attempt_seq
    FROM batch_items
    WHERE id = ANY($1::bigint[]) AND status = 'running' AND lease_expires_at <= now()
    ORDER BY id
    FOR NO KEY UPDATE
"""

_CLAIM_ITEMS_SQL = """
    UPDATE batch_items
    SET status = 'running',
        attempts = attempts + 1,
        attempt_seq = attempt_seq + 1,
        claimed_by = $2,
        lease_expires_at = now() + make_interval(secs => $3),
        started_at = COALESCE(started_at, now()),
        next_attempt_at = NULL
    WHERE id = ANY($1::bigint[])
      AND batch_id = ANY($4::text[])
      AND model_id = $5
      AND (
          (status = 'queued' AND (next_attempt_at IS NULL OR next_attempt_at <= now()))
          OR (status = 'running' AND lease_expires_at <= now())
      )
    RETURNING id, batch_id, custom_id, model_id, request, attempts, attempt_seq, error
"""

_OPEN_ATTEMPTS_SQL = """
    INSERT INTO batch_attempts (item_id, attempt_no, batch_id, worker_id)
    SELECT * FROM unnest($1::bigint[], $2::int[], $3::text[], $4::text[])
    ON CONFLICT (item_id, attempt_no) DO NOTHING
"""

# Marks the batches a claim served, each with its place in the service order.
_CLAIM_TOUCH_BATCHES_SQL = """
    UPDATE batch_jobs AS j
    SET last_claimed_at = now(),
        claim_seq = t.seq,
        in_progress_at = CASE WHEN j.status = 'validating' THEN now() ELSE j.in_progress_at END,
        status = CASE WHEN j.status = 'validating' THEN 'in_progress' ELSE j.status END
    FROM unnest($1::text[], $2::bigint[]) AS t(id, seq)
    WHERE j.id = t.id
"""

# Marks the users a claim served, each with its place in the service order.
_CLAIM_TOUCH_USERS_SQL = """
    INSERT INTO batch_user_state (user_id, last_claimed_at, claim_seq)
    SELECT t.user_id, now(), t.seq FROM unnest($1::text[], $2::bigint[]) AS t(user_id, seq)
    ON CONFLICT (user_id) DO UPDATE SET
        last_claimed_at = EXCLUDED.last_claimed_at, claim_seq = EXCLUDED.claim_seq
"""

_NEXT_SEQ_SQL = "SELECT nextval('batch_claim_seq') AS seq FROM generate_series(1, $1)"

# The batch of an item, locked before the item itself (see the lock order). A
# batch being deleted is not found: a worker's late write to it is a no-op, as
# it is once the rows are gone, and never seals it or queues its webhook.
_LOCK_ITEM_BATCH_SQL = """
    SELECT id, status, user_id
    FROM batch_jobs
    WHERE id = (SELECT batch_id FROM batch_items WHERE id = $1)
      AND delete_requested_at IS NULL
    FOR NO KEY UPDATE
"""

# The guard every worker write carries: the item is still running under this
# worker's claim, at this attempt.
_ITEM_GUARD = "id = $1 AND status = 'running' AND claimed_by = $2 AND attempt_seq = $3"

_COMPLETE_ITEM_SQL = f"""
    UPDATE batch_items
    SET status = $4, response = $5::jsonb, error = $6::jsonb, status_code = $7,
        prompt_tokens = $8, completion_tokens = $9,
        cost_usd = CASE WHEN $10::numeric IS NULL THEN cost_usd
                        ELSE COALESCE(cost_usd, 0) + $10::numeric END,
        request_id = $11, usage = $12::jsonb,
        cost_status = CASE WHEN $13::text = 'unknown' OR cost_status = 'unknown' THEN 'unknown'
                           ELSE 'known' END,
        completed_at = now(), lease_expires_at = NULL, next_attempt_at = NULL
    WHERE {_ITEM_GUARD}
"""

_RETRY_ITEM_SQL = f"""
    UPDATE batch_items
    SET status = 'queued', next_attempt_at = $4, error = $5::jsonb,
        cost_usd = CASE WHEN $6::numeric IS NULL THEN cost_usd
                        ELSE COALESCE(cost_usd, 0) + $6::numeric END,
        cost_status = CASE WHEN $7::text = 'unknown' OR cost_status = 'unknown' THEN 'unknown'
                           ELSE cost_status END,
        claimed_by = NULL, lease_expires_at = NULL
    WHERE {_ITEM_GUARD}
"""

_RELEASE_ITEM_SQL = f"""
    UPDATE batch_items
    SET status = 'queued', attempts = GREATEST(attempts - 1, 0), next_attempt_at = $4,
        cost_status = CASE WHEN $5::text = 'unknown' THEN 'unknown' ELSE cost_status END,
        claimed_by = NULL, lease_expires_at = NULL
    WHERE {_ITEM_GUARD}
"""

# Closes an attempt once; a second report changes nothing.
_CLOSE_ATTEMPT_SQL = """
    UPDATE batch_attempts
    SET finished_at = now(), outcome = $3, status_code = $4, request_id = $5,
        usage = $6::jsonb, cost_usd = $7, cost_status = $8, error = $9::jsonb
    WHERE item_id = $1 AND attempt_no = $2 AND outcome IS NULL
"""

# What the open items of a batch in each of these statuses become when it
# settles: the item status, and the error recorded (None keeps the item's own).
_ITEM_VERDICTS: dict[str, tuple[str, dict[str, str] | None]] = {
    "cancelling": ("cancelled", None),
    "failed": (
        "failed",
        {"code": "batch_failed", "message": "The batch failed before this request ran."},
    ),
    "expired": (
        "expired",
        {
            "code": "batch_expired",
            "message": "The batch's completion window ended before this request ran.",
        },
    ),
}

# Running items whose lease ran out, in a batch that can no longer be claimed
# from: their attempt was abandoned by a worker that is gone.
_EXPIRED_RUNNING_SQL = """
    SELECT id, attempt_seq FROM batch_items
    WHERE batch_id = $1 AND status = 'running' AND lease_expires_at <= now()
    ORDER BY id
"""

# Queued items, and running ones whose lease has run out: in a batch that can no
# longer be claimed from, nothing would ever pick those up again.
_SETTLE_ITEMS_SQL = """
    UPDATE batch_items
    SET status = $2, error = COALESCE($3::jsonb, error), completed_at = now(),
        next_attempt_at = NULL, lease_expires_at = NULL
    WHERE batch_id = $1
      AND (status = 'queued' OR (status = 'running' AND lease_expires_at <= now()))
"""

_HAS_OPEN_ITEMS_SQL = (
    "SELECT EXISTS (SELECT 1 FROM batch_items "
    "WHERE batch_id = $1 AND status IN ('queued', 'running'))"
)

# Whether a model (``$1``) has an item queued in an active batch. Driven from
# the few active batches, each looked up in ``idx_batch_items_open``: no index
# leads with an item's model, so asking ``batch_items`` alone reads all of it.
_HAS_QUEUED_ITEMS_SQL = """
    SELECT EXISTS (
        SELECT 1 FROM batch_jobs AS j
        WHERE j.status IN ('validating', 'in_progress', 'cancelling')
          AND EXISTS (
              SELECT 1 FROM batch_items AS i
              WHERE i.batch_id = j.id AND i.model_id = $1 AND i.status = 'queued'
          )
    )
"""

# A failed item whose error may pass on a new attempt. ``error`` is always an
# object on a failed item; COALESCE keeps an unexpected NULL out of the
# comparison.
_RETRYABLE_FAILURE_SQL = "COALESCE(error->>'code', '') = ANY($2::text[])"

_RETRYABLE_ITEMS_SQL = f"""
    SELECT custom_id, model_id, request
    FROM batch_items
    WHERE batch_id = $1 AND status = 'failed' AND {_RETRYABLE_FAILURE_SQL}
    ORDER BY id
"""

_NON_RETRYABLE_FAILED_COUNT_SQL = f"""
    SELECT count(*)
    FROM batch_items
    WHERE batch_id = $1 AND status = 'failed' AND NOT ({_RETRYABLE_FAILURE_SQL})
"""

# The final status of a batch once no open item is left, by its current status.
_FINAL_STATUS: dict[str, str] = {
    "validating": "completed",
    "in_progress": "completed",
    "cancelling": "cancelled",
    "failed": "failed",
    "expired": "expired",
}
# The timestamp column a final status sets.
_STATUS_TIMESTAMP: dict[str, str] = {
    "completed": "completed_at",
    "cancelled": "cancelled_at",
    "failed": "failed_at",
    "expired": "expired_at",
}

# Batches a sweep settles: active ones with no open item left, and those that
# can no longer be claimed from but hold a running item whose lease ran out.
_SWEEP_SETTLE_CANDIDATES_SQL = f"""
    SELECT j.id
    FROM batch_jobs AS j
    WHERE j.status IN ('validating', 'in_progress', 'cancelling', 'failed', 'expired')
      AND j.phase = 'runnable'
      AND {_supported_kinds_sql("j")}
      AND NOT EXISTS (
          SELECT 1 FROM batch_items AS i
          WHERE i.batch_id = j.id AND i.status IN ('queued', 'running')
      )
      AND (j.status IN ('validating', 'in_progress', 'cancelling') OR j.schema_version >= 2)
    UNION
    SELECT i.batch_id
    FROM batch_items AS i
    JOIN batch_jobs AS j ON j.id = i.batch_id
    WHERE i.status = 'running'
      AND i.lease_expires_at <= now()
      AND j.status IN ('cancelling', 'failed', 'expired')
      AND {_supported_kinds_sql("j")}
"""

# When a batch's results became final, for retention and idempotency expiry:
# its sealing, or (stored before phases existed) its final status.
_ENDED_AT = "COALESCE(j.sealed_at, j.completed_at, j.failed_at, j.expired_at, j.cancelled_at)"

# A batch the retention purge may delete now (``$1``: the deployment's retention
# in days): a finished batch past its retention (its own, frozen at creation,
# else the deployment's), or one whose deletion waited for a download. Only
# kinds this worker supports, never one a download is reading
# (``read_lease_until`` is on the row itself, so a reader that renewed after the
# purge's snapshot makes the locked row fail the recheck), and never one with a
# live upstream call.
#
# The retention is each batch's own, so no index on the end time can bound the
# batches past it: finding them reads every finished batch.
_PURGEABLE = f"""(
    (
        (
            j.status IN ('completed', 'failed', 'expired', 'cancelled')
            AND j.phase IN ('runnable', 'sealed')
            AND {_ENDED_AT}
                < now() - make_interval(
                    secs => COALESCE(j.retention_seconds, $1::bigint * 86400)::double precision)
        )
        OR j.delete_requested_at IS NOT NULL
    )
    AND {_supported_kinds_sql("j")}
    AND (j.read_lease_until IS NULL OR j.read_lease_until <= now())
    AND NOT EXISTS (
        SELECT 1 FROM batch_read_leases AS l
        WHERE l.batch_id = j.id AND l.expires_at > now()
    )
    AND NOT EXISTS (
        SELECT 1 FROM batch_items AS i
        WHERE i.batch_id = j.id AND i.status = 'running' AND i.lease_expires_at > now()
    )
)"""

# Up to ``$2`` batches to purge, oldest first, none of those in ``$3`` (tried
# already). One read of the table finds a sweep's worth; each is then purged by
# :data:`_PURGE_ONE_SQL`, which checks it again under its row lock.
_PURGE_CANDIDATES_SQL = f"""
    SELECT j.id
    FROM batch_jobs AS j
    WHERE {_PURGEABLE}
      AND j.id <> ALL($3::text[])
    ORDER BY COALESCE(j.delete_requested_at, {_ENDED_AT})
    LIMIT $2
"""

# Lock batch ``$2`` if it may be purged now, as :data:`_PURGE_ONE_SQL` does, and
# mark it deleted: hidden from every lookup, no download starts on the items a
# purge's slices leave, and a purge cut short stays purgeable for the next sweep.
#
# ``delete_requested_at`` therefore means "being deleted", by its owner or by
# the retention purge: every reader takes it as "hide this batch", none as "its
# owner deleted it". A purge cut short sorts by its mark in
# :data:`_PURGE_CANDIDATES_SQL` from then on, behind the batches that ended or
# were deleted before it, so it cannot hold the head of the queue.
_PURGE_MARK_SQL = f"""
    UPDATE batch_jobs SET delete_requested_at = COALESCE(delete_requested_at, now())
    WHERE id = (
        SELECT j.id FROM batch_jobs AS j
        WHERE j.id = $2 AND {_PURGEABLE}
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
"""

# Purge batch ``$2`` if it may be purged now, with its items. Its idempotency
# records keep the expiry its end gave them (24 hours after it), so a purge
# never leaves one behind for good. A batch another sweep is purging is skipped.
_PURGE_ONE_SQL = f"""
    WITH victim AS (
        SELECT j.id, {_ENDED_AT} AS ended_at
        FROM batch_jobs AS j
        WHERE j.id = $2 AND {_PURGEABLE}
        FOR UPDATE SKIP LOCKED
    ),
    tombstones AS (
        UPDATE batch_idempotency AS r
        SET deleted_at = COALESCE(r.deleted_at, now()),
            expires_at = COALESCE(
                r.expires_at,
                victim.ended_at + make_interval(secs => {IDEMPOTENCY_RETENTION_SECONDS}),
                now() + make_interval(secs => {IDEMPOTENCY_RETENTION_SECONDS})
            )
        FROM victim
        WHERE r.batch_id = victim.id
        RETURNING r.batch_id
    ),
    derived AS (
        UPDATE batch_files AS f
        SET deleted_at = COALESCE(f.deleted_at, now())
        FROM victim
        WHERE f.adopted_by_batch_id = victim.id
        RETURNING f.id
    )
    DELETE FROM batch_jobs WHERE id IN (SELECT id FROM victim)
    RETURNING id
"""

# An idempotency record still counts while its batch is active, for 24 hours
# after the batch ended (or was deleted), and not after.
_IDEMPOTENCY_LIVE = f"""
    COALESCE(
        r.expires_at,
        (SELECT {_ENDED_AT} + make_interval(secs => {IDEMPOTENCY_RETENTION_SECONDS})
         FROM batch_jobs AS j
         WHERE j.id = r.batch_id
           AND j.status IN ('completed', 'failed', 'expired', 'cancelled')
           AND j.phase IN ('runnable', 'sealed')),
        'infinity'::timestamptz
    ) > now()
"""


def new_event_id() -> str:
    """Return a new webhook event id."""
    return f"evt_{secrets.token_hex(16)}"


class BatchStore:
    """Postgres-backed store for batch jobs, their items and per-model caps."""

    def __init__(self, pool: Any) -> None:
        """Wrap an asyncpg pool."""
        self._pool = pool
        # Each batch's result budget as this process counts it (see
        # result_budget_spent): read from the database the first time a batch
        # needs it, then moved on by every completion that commits. Only
        # committed state is ever written here.
        self._result_counts: OrderedDict[str, _ResultCount] = OrderedDict()
        # Per batch, this process's completions that judge its result budget,
        # taken one at a time (see _budget_turn); a batch is listed only while
        # one of them holds or awaits its turn.
        self._budget_turns: dict[str, _BudgetTurn] = {}

    @property
    def pool(self) -> Any:
        """Return the asyncpg pool this store and the file and webhook stores share."""
        return self._pool

    def on_connection(self, connection: Any) -> BatchStore:
        """This store on one connection, for writes that share the caller's transaction.

        A configuration restore writes the per-model caps inside the
        ``app_config`` transaction; the caller owns the connection.
        """
        return BatchStore(SingleConnectionPool(connection))

    # -- admission ---------------------------------------------------------------

    async def find_idempotent(
        self, *, owner_id: str, api_surface: str, key: str
    ) -> dict[str, Any] | None:
        """Look an ``Idempotency-Key`` up for its owner, outside any lock.

        Returns:
            ``{"batch_id", "request_digest", "deleted"}`` or None when the key
            is unused (or its record has expired).
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"""
                SELECT r.batch_id, r.request_digest,
                       (r.deleted_at IS NOT NULL
                        OR NOT EXISTS (SELECT 1 FROM batch_jobs j
                                       WHERE j.id = r.batch_id
                                         AND j.delete_requested_at IS NULL)) AS deleted
                FROM batch_idempotency AS r
                WHERE r.owner_id = $1 AND r.api_surface = $2 AND r.idem_key = $3
                  AND {_IDEMPOTENCY_LIVE}
                """,
                owner_id,
                api_surface,
                key,
            )
        if row is None:
            return None
        return {
            "batch_id": row["batch_id"],
            "request_digest": row["request_digest"],
            "deleted": bool(row["deleted"]),
        }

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
        api_surface: str = SURFACE_OPENAI_INLINE,
        target: str = TARGET_CHAT,
        protocol_profile: str | None = None,
        phase: str = PHASE_RUNNABLE,
        status: str = "validating",
        input_file_id: str | None = None,
        retention_seconds: int | None = None,
        idempotency: dict[str, str] | None = None,
        max_active: int | None = None,
        max_queued: int | None = None,
        max_per_hour: int | None = None,
    ) -> dict[str, Any]:
        """Store a new batch and all of its items in one transaction.

        Args:
            batch_id: The batch id.
            user_id: Its owner.
            key_hash: HMAC of the API key that created it (None when user auth
                is disabled); the worker re-authenticates it before each item.
            endpoint: The target endpoint, e.g. ``/v1/chat/completions``.
            model_ids: The models the items use. A model an item names but
                this list lacks is added, so no item can be stranded.
            items: ``{"custom_id", "model_id", "request"}`` per request, in
                submission order; item ids follow it. An item carrying an
                ``error`` (``{"code", "message", ...}``) failed admission: it is
                stored already ``failed`` and never claimed.
            metadata: The caller's metadata, or None.
            completion_window_seconds: Time the batch has before its
                unstarted items expire; None for no window (``expires_at``
                stays null and the batch never expires).
            api_surface: ``openai_inline`` or ``openai_file`` (``anthropic`` only
                for a batch stored the way the retired Message Batches API stored them).
            target: ``chat``, ``completions``, ``embeddings``, ``messages`` or
                ``responses``.
            protocol_profile: The protocol version the batch was created under
                (the ``anthropic-version`` of a Messages batch).
            phase: ``runnable``, or ``validating`` for a file batch whose items
                the validator adds later.
            status: The initial status.
            input_file_id: The uploaded input of a file batch.
            retention_seconds: How long the finished batch is kept, frozen now.
            idempotency: ``{"key", "digest"}`` to record the batch under an
                ``Idempotency-Key``; checked again under the user's lock.
            max_active: The user's cap on unfinished batches, or None.
            max_queued: The user's cap on unfinished requests, or None.
            max_per_hour: The user's cap on batches created in the last
                hour, or None.

        Returns:
            The batch row. With ``idempotency``, when another create with the
            same key committed first, that batch's row with ``"replayed":
            True`` instead.

        Raises:
            BatchOwnerUnavailable: An authenticated owner no longer exists,
                is not active, or has a hard-delete in progress.
            BatchLimitExceeded: A per-user cap would be exceeded.
            IdempotencyConflict: The key was used for a different request.
            IdempotencyTombstoned: The key's batch was deleted.
            BatchItemUnstorable: An item's request is nested too deeply to
                store; nothing was stored.
            ValueError: Two items share a ``custom_id``, or one holds a NUL
                character (which a text column cannot store).
        """
        seen: set[str] = set()
        for item in items:
            custom_id = item["custom_id"]
            if custom_id in seen:
                raise ValueError(f"custom_id {custom_id!r} appears more than once")
            if "\x00" in custom_id:
                raise ValueError("custom_id must not contain a NUL character")
            seen.add(custom_id)
        models = list(
            dict.fromkeys(
                [*model_ids, *(item["model_id"] for item in items if item.get("error") is None)]
            )
        )
        # Encoded before the pool is acquired: an unstorable request is refused
        # before any connection or lock is taken.
        encoded = await _dump_requests(items)
        queued_records = [
            (batch_id, item["custom_id"], item["model_id"], request, item.get("line_no"))
            for item, request in zip(items, encoded, strict=True)
            if item.get("error") is None
        ]
        failed_records = [
            (
                batch_id,
                item["custom_id"],
                item["model_id"],
                request,
                item.get("line_no"),
                "failed",
                _dump_json(item["error"]),
                item["error"].get("status"),
            )
            for item, request in zip(items, encoded, strict=True)
            if item.get("error") is not None
        ]
        async with self._pool.acquire() as conn, conn.transaction():
            if key_hash is not None:
                await self._lock_owner(conn, user_id)
            await conn.execute(_CLAIM_LOCK_SQL, _USER_ADMISSION_LOCK_CLASS, user_id)
            if idempotency is not None:
                replay = await self._idempotent_replay(
                    conn, user_id, api_surface, idempotency["key"], idempotency["digest"]
                )
                if replay is not None:
                    return replay
            await self._check_user_caps(
                conn,
                user_id,
                max_active=max_active,
                max_queued=max_queued,
                requested=len(queued_records),
                max_per_hour=max_per_hour,
            )
            if input_file_id is not None:
                await self._pin_input(conn, input_file_id, user_id)
            return await self._insert_batch(
                conn,
                batch_id=batch_id,
                user_id=user_id,
                key_hash=key_hash,
                endpoint=endpoint,
                models=models,
                request_count=len(items),
                metadata=metadata,
                completion_window_seconds=completion_window_seconds,
                api_surface=api_surface,
                target=target,
                protocol_profile=protocol_profile,
                phase=phase,
                status=status,
                input_file_id=input_file_id,
                retention_seconds=retention_seconds,
                idempotency=idempotency,
                queued_records=queued_records,
                failed_records=failed_records,
            )

    async def _lock_owner(self, conn: Any, user_id: str) -> None:
        """Hold the owner's row (``FOR SHARE``) and refuse an owner no longer active.

        Raises:
            BatchOwnerUnavailable: The owner is gone, inactive or being hard-deleted.
        """
        owner = await conn.fetchrow(
            "SELECT status, hard_delete_pending FROM users WHERE id = $1 FOR SHARE",
            user_id,
        )
        if owner is None or owner["status"] != "active" or owner["hard_delete_pending"]:
            raise BatchOwnerUnavailable(user_id)

    async def _insert_batch(
        self,
        conn: Any,
        *,
        batch_id: str,
        user_id: str,
        key_hash: str | None,
        endpoint: str,
        models: list[str],
        request_count: int,
        metadata: dict[str, Any] | None,
        completion_window_seconds: int | None,
        api_surface: str,
        target: str,
        protocol_profile: str | None,
        phase: str,
        status: str,
        input_file_id: str | None,
        retention_seconds: int | None,
        idempotency: dict[str, str] | None,
        queued_records: list[tuple[Any, ...]],
        failed_records: list[tuple[Any, ...]],
        console: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert a batch, its idempotency record and its items on *conn*.

        Runs inside the caller's transaction, after the caller took the
        owner's admission lock and checked replay and caps; it neither opens a
        connection nor commits. ``console`` carries the columns of a batch
        created in the console (``display_name``, ``description``,
        ``console_spec``); ``created_via`` is then ``console``.
        """
        console = console or {}
        row = await conn.fetchrow(
            f"""
            INSERT INTO batch_jobs
                (id, user_id, key_hash, endpoint, model_ids, request_count,
                 metadata, expires_at, api_surface, target, schema_version,
                 protocol_profile, phase, status, input_file_id, retention_seconds,
                 idempotency_key, in_progress_at, display_name, description,
                 created_via, console_spec, cache_read_tokens)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb,
                    now() + make_interval(secs => $8::double precision), $9, $10, $11, $12, $13, $14,
                    $15, $16, $17, CASE WHEN $14 = 'in_progress' THEN now() END,
                    $18, $19, $20, $21::jsonb, 0)
            RETURNING {_BATCH_COLUMNS}
            """,
            batch_id,
            user_id,
            key_hash,
            endpoint,
            json.dumps(models),
            request_count,
            _dump_json(metadata),
            None if completion_window_seconds is None else float(completion_window_seconds),
            api_surface,
            target,
            SCHEMA_VERSION,
            protocol_profile,
            phase,
            status,
            input_file_id,
            retention_seconds,
            idempotency["key"] if idempotency else None,
            console.get("display_name"),
            console.get("description"),
            "console" if console else None,
            _dump_json(console.get("console_spec")),
        )
        if idempotency is not None:
            await conn.execute(
                """
                INSERT INTO batch_idempotency
                    (owner_id, api_surface, idem_key, request_digest, batch_id)
                VALUES ($1, $2, $3, $4, $5)
                """,
                user_id,
                api_surface,
                idempotency["key"],
                idempotency["digest"],
                batch_id,
            )
        if queued_records:
            await conn.copy_records_to_table(
                "batch_items", records=queued_records, columns=_ITEM_COPY_COLUMNS
            )
        if failed_records:
            await self._insert_failed_items(conn, failed_records)
            await conn.execute(
                "UPDATE batch_jobs SET failed_count = failed_count + $2 WHERE id = $1",
                batch_id,
                len(failed_records),
            )
        if phase == PHASE_RUNNABLE and (failed_records or not queued_records):
            # Every request may have failed admission: no item will ever
            # report back, so the batch is final now.
            await self._settle(conn, batch_id, status)
            row = await conn.fetchrow(
                f"SELECT {_BATCH_COLUMNS} FROM batch_jobs WHERE id = $1", batch_id
            )
        return _batch_row(row)

    async def create_console_batch(
        self,
        *,
        batch_id: str,
        user_id: str,
        key_hash: str,
        endpoint: str,
        target: str,
        source_file_id: str,
        source_sha256: str,
        derived: dict[str, Any] | None,
        file_retention_seconds: int,
        completion_window_seconds: int | None,
        retention_seconds: int,
        idempotency: dict[str, str],
        max_active: int | None,
        max_queued: int | None,
        console: dict[str, Any],
        max_per_hour: int | None = None,
    ) -> dict[str, Any]:
        """Store a console batch over its source file, adopting its stored-request copy.

        One transaction, with locks in the admission order -- the owner's row,
        the owner's admission lock, the source file, then the derived file:

        1. The idempotency key is looked up under the lock **before** the
           caps, so a retry of a submission that already committed returns
           that batch even when the active-batch cap is now full. A console
           batch also answers a key whose record has expired, as long as the
           batch itself is still stored (its row keeps the key and the
           request digest), so a late retry never creates a second batch.
        2. The caps.
        3. The source file is locked ``FOR UPDATE`` -- which waits for, and
           is waited for by, a deletion's ``UPDATE`` of the row -- and checked
           again: the owner's, a ready upload, not deleted, not expired, not
           itself a derived file, and the bytes previewed (``source_sha256``).
        4. The derived file (``derived``: ``{"file_id", "sha256",
           "line_count"}``, written ``uploading`` beforehand), when there is
           one, becomes ready, adopted by this batch and expiring no later
           than its source; the batch reads it as its input. Without one the
           batch reads the source itself.
        5. The batch row, as a file batch in ``validating``, and its
           idempotency record.

        Nothing is visible until it commits. On a replay or a refusal the
        derived file is left ``uploading`` for the caller (or the collector)
        to remove.

        Returns:
            The batch row; the replayed batch's with ``"replayed": True``.

        Raises:
            BatchOwnerUnavailable: The owner is no longer active.
            BatchLimitExceeded: A per-user cap would be exceeded.
            BatchInputUnavailable: The source (or the derived file) is gone.
            IdempotencyConflict: The key was used for a different submission.
            IdempotencyTombstoned: The key's batch was deleted.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await self._lock_owner(conn, user_id)
            await conn.execute(_CLAIM_LOCK_SQL, _USER_ADMISSION_LOCK_CLASS, user_id)
            replay = await self._idempotent_replay(
                conn, user_id, SURFACE_OPENAI_FILE, idempotency["key"], idempotency["digest"]
            )
            if replay is None:
                replay = await self._console_row_replay(
                    conn, user_id, idempotency["key"], idempotency["digest"]
                )
            if replay is not None:
                return replay
            await self._check_user_caps(
                conn,
                user_id,
                max_active=max_active,
                max_queued=max_queued,
                requested=0,
                max_per_hour=max_per_hour,
            )
            # Lock first, then judge the row in a statement of its own. A
            # ``FOR UPDATE`` that waited for another holder returns the row as
            # it read it before waiting when nobody changed it, with
            # ``now()`` the transaction's start: a source that expired during
            # the wait would still pass. The second statement reads the row
            # as committed after the lock and the clock as it is now.
            locked = await conn.fetchval(
                "SELECT id FROM batch_files WHERE id = $1 AND user_id = $2 FOR UPDATE",
                source_file_id,
                user_id,
            )
            source = None
            if locked is not None:
                source = await conn.fetchrow(
                    """
                    SELECT id, sha256, expires_at FROM batch_files
                    WHERE id = $1 AND user_id = $2 AND kind = 'upload' AND purpose = 'batch'
                      AND status = 'ready' AND deleted_at IS NULL
                      AND (expires_at IS NULL OR expires_at > clock_timestamp())
                      AND derived_from_file_id IS NULL
                    """,
                    source_file_id,
                    user_id,
                )
            if source is None or source["sha256"] != source_sha256:
                raise BatchInputUnavailable(source_file_id)
            input_file_id = source_file_id
            if derived is not None:
                adopted = await conn.fetchval(
                    """
                    UPDATE batch_files
                    SET status = 'ready', sha256 = $4, line_count = $5, ready_at = now(),
                        adopted_by_batch_id = $3,
                        expires_at = LEAST($6::timestamptz,
                                           clock_timestamp() + make_interval(secs => $7))
                    WHERE id = $1 AND user_id = $2 AND kind = 'upload'
                      AND status = 'uploading' AND derived_from_file_id = $8
                      AND adopted_by_batch_id IS NULL AND deleted_at IS NULL
                    RETURNING id
                    """,
                    derived["file_id"],
                    user_id,
                    batch_id,
                    derived["sha256"],
                    derived["line_count"],
                    source["expires_at"],
                    float(file_retention_seconds),
                    source_file_id,
                )
                if adopted is None:
                    raise BatchInputUnavailable(derived["file_id"])
                input_file_id = derived["file_id"]
            return await self._insert_batch(
                conn,
                batch_id=batch_id,
                user_id=user_id,
                key_hash=key_hash,
                endpoint=endpoint,
                models=[],
                request_count=0,
                metadata=None,
                completion_window_seconds=completion_window_seconds,
                api_surface=SURFACE_OPENAI_FILE,
                target=target,
                protocol_profile=None,
                phase=PHASE_VALIDATING,
                status="validating",
                input_file_id=input_file_id,
                retention_seconds=retention_seconds,
                idempotency=idempotency,
                queued_records=[],
                failed_records=[],
                console=console,
            )

    async def _console_row_replay(
        self, conn: Any, owner_id: str, key: str, digest: str
    ) -> dict[str, Any] | None:
        """A console batch still stored under *key*, once its idempotency record is gone.

        The record lives until a day after the batch ends; the batch itself
        until its retention runs out. In between, the row (which keeps the key
        and, in ``console_spec``, the request digest) still answers a retry.

        Raises:
            IdempotencyConflict: The batch was created from a different submission.
        """
        row = await conn.fetchrow(
            f"SELECT {_BATCH_COLUMNS} FROM batch_jobs "
            "WHERE user_id = $1 AND created_via = 'console' AND idempotency_key = $2 "
            "AND delete_requested_at IS NULL ORDER BY created_at DESC LIMIT 1",
            owner_id,
            key,
        )
        if row is None:
            return None
        batch = _batch_row(row)
        spec = batch.get("console_spec") or {}
        if spec.get("request_digest") != digest:
            raise IdempotencyConflict(batch["id"])
        return {**batch, "replayed": True}

    async def find_console_submission(self, *, user_id: str, key: str) -> dict[str, Any]:
        """What a console submission key is known to have created, read only.

        Returns:
            ``{"batch": row or None, "record": "live" | "deleted" | None}``:
            the console batch still stored under the key (whether or not its
            idempotency record has expired), and the state of that record.
            Neither means the outcome can no longer be established here.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_BATCH_COLUMNS} FROM batch_jobs "
                "WHERE user_id = $1 AND created_via = 'console' AND idempotency_key = $2 "
                "AND delete_requested_at IS NULL ORDER BY created_at DESC LIMIT 1",
                user_id,
                key,
            )
        record = await self.find_idempotent(
            owner_id=user_id, api_surface=SURFACE_OPENAI_FILE, key=key
        )
        state = None if record is None else ("deleted" if record["deleted"] else "live")
        return {"batch": _batch_row(row) if row is not None else None, "record": state}

    async def active_batch_credential(self, user_id: str) -> dict[str, Any] | None:
        """The account's active, unexpired API key a console batch would run under, or None.

        ``{"key_id", "key_prefix", "key_hash"}``. The hash never leaves the
        server; callers show the prefix and confirm a revision derived from it.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, key_prefix, key_hash FROM api_keys "
                "WHERE user_id = $1 AND status = 'active' "
                "AND (expires_at IS NULL OR expires_at > now()) "
                "ORDER BY created_at DESC LIMIT 1",
                user_id,
            )
        if row is None:
            return None
        return {"key_id": row["id"], "key_prefix": row["key_prefix"], "key_hash": row["key_hash"]}

    async def request_page(
        self,
        batch_id: str,
        *,
        max_bytes: int,
        statuses: frozenset[str] | None = None,
        after: int = 0,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], bool]:
        """A page of a batch's stored requests, bounded by count and by size.

        Requests in submission order, only those in ``statuses`` when given,
        holding no more of them than fit in *max_bytes* of their stored JSON
        text (always one at least): a request may be megabytes. Each row is ``id, custom_id, request_text,
        status, bytes``: the request left as its stored JSON text, for the
        caller to decode one at a time (:func:`load_request`), and ``bytes``
        the size of that text.

        Returns:
            ``(rows, more)``: the rows, and whether the batch has requests
            after the last one returned.
        """
        rows, more = await self._sized_page(
            _REQUEST_SIZES_SQL, _REQUEST_PAGE_SQL, batch_id, after, statuses, limit, max_bytes
        )
        return [
            {
                "id": row["id"],
                "custom_id": row["custom_id"],
                "request_text": row["request"],
                "status": row["status"],
                "bytes": int(row["bytes"] or 0),
            }
            for row in rows
        ], more

    async def _sized_page(
        self,
        sizes_sql: str,
        page_sql: str,
        batch_id: str,
        after: int,
        statuses: frozenset[str] | None,
        limit: int,
        max_bytes: int,
    ) -> tuple[list[Any], bool]:
        """Read one page by count and by size (see :data:`_RESULT_SIZES_SQL`)."""
        budget = max(1, int(max_bytes))
        wanted = sorted(statuses) if statuses is not None else None
        async with self._pool.acquire() as conn:
            sizes = await conn.fetch(sizes_sql, batch_id, after, wanted, limit + 1)
            ids: list[int] = []
            stored = 0
            for row in sizes[:limit]:
                size = int(row["stored"] or 0)
                if ids and stored + size > budget:
                    break
                ids.append(row["id"])
                stored += size
            if not ids:
                return [], False
            rows = await conn.fetch(page_sql, batch_id, ids, budget, len(ids))
        if not rows:
            # The batch went away between the two reads.
            return [], False
        return rows, len(rows) < len(sizes)

    async def item_contents(
        self, batch_id: str, *, max_bytes: int, after: int = 0, limit: int = 50
    ) -> tuple[list[dict[str, Any]], bool]:
        """A page of a batch's items with what was sent and answered (administrators).

        In submission order: ``id, custom_id, model_id, status, status_code,
        attempts, request, response, error, prompt_tokens, completion_tokens,
        completed_at``. ``response`` and ``error`` are None until the item
        has an outcome. Bounded by count and by size, as :meth:`result_page`
        is: no more items than fit in *max_bytes* of their stored request,
        response and error (always one at least), since a request and a
        response may each be megabytes.

        Returns:
            ``(rows, more)``: the rows, and whether the batch has items after
            the last one returned.
        """
        rows, more = await self._sized_page(
            _CONTENT_SIZES_SQL, _CONTENT_PAGE_SQL, batch_id, after, None, limit, max_bytes
        )
        page: list[dict[str, Any]] = []
        decoded = 0
        for row in rows:
            page.append(
                {
                    "id": row["id"],
                    "custom_id": row["custom_id"],
                    "model_id": row["model_id"],
                    "status": row["status"],
                    "status_code": row["status_code"],
                    "attempts": row["attempts"],
                    "request": _load_json(row["request"]),
                    "response": _load_json(row["response"]),
                    "error": _load_json(row["error"]),
                    "prompt_tokens": row["prompt_tokens"],
                    "completion_tokens": row["completion_tokens"],
                    "completed_at": row["completed_at"],
                }
            )
            decoded += int(row["bytes"] or 0)
            if decoded >= _CONTENT_YIELD_BYTES:
                decoded = 0
                await asyncio.sleep(0)
        return page, more

    async def _pin_input(self, conn: Any, file_id: str, user_id: str) -> None:
        """Hold a file batch's input for the batch being created, or refuse it.

        Run in the create transaction. The upload's row is locked ``FOR KEY
        SHARE`` and re-read: a collection holding it (``FOR UPDATE``) is
        waited for, and once it has deleted the row nothing is found and the
        batch is refused. A collection that comes later finds the row locked
        or, after this commits, the validating batch that pins it (see
        :meth:`BatchFileStore.collect_garbage`). The router's earlier check is
        not enough on its own: the input may be deleted or expire in between.

        Raises:
            BatchInputUnavailable: The upload is gone, deleted, expired, not
                ready or not the user's.
        """
        found = await conn.fetchval(
            """
            SELECT id FROM batch_files
            WHERE id = $1 AND user_id = $2 AND kind = 'upload' AND purpose = 'batch'
              AND status = 'ready' AND deleted_at IS NULL
              AND (expires_at IS NULL OR expires_at > now())
            FOR KEY SHARE
            """,
            file_id,
            user_id,
        )
        if found is None:
            raise BatchInputUnavailable(file_id)

    async def _insert_failed_items(self, conn: Any, failed_records: list[tuple[Any, ...]]) -> None:
        """Insert the items that failed admission, encoded by :meth:`create_batch`."""
        await conn.copy_records_to_table(
            "batch_items",
            records=[(*record, datetime.now(UTC)) for record in failed_records],
            columns=_FAILED_ITEM_COPY_COLUMNS,
        )

    async def _idempotent_replay(
        self, conn: Any, owner_id: str, api_surface: str, key: str, digest: str
    ) -> dict[str, Any] | None:
        """Under the user's admission lock: the batch a key already made, or None.

        An ``Idempotency-Key`` belongs to the account, not to one input method:
        a live record of the key under the other ``/v1/batches`` surface (an
        inline batch for a file create, or the reverse) is a different request.
        It is read here, under the admission lock the create transaction
        holds, so two creates racing with one key across the input methods
        make one batch, and the other is refused.

        Raises:
            IdempotencyConflict: The key was used for a different request, by
                this input method or the other.
            IdempotencyTombstoned: The key's batch (for this request) was deleted.
        """
        surfaces = list(_KEY_SHARING_SURFACES) if api_surface in _KEY_SHARING_SURFACES else []
        records = await conn.fetch(
            f"""
            SELECT r.api_surface, r.batch_id, r.request_digest, r.deleted_at
            FROM batch_idempotency AS r
            WHERE r.owner_id = $1 AND r.idem_key = $3
              AND (r.api_surface = $2 OR r.api_surface = ANY($4::text[]))
              AND {_IDEMPOTENCY_LIVE}
            FOR UPDATE OF r
            """,
            owner_id,
            api_surface,
            key,
            surfaces,
        )
        record = next((r for r in records if r["api_surface"] == api_surface), None)
        other = next((r for r in records if r["api_surface"] != api_surface), None)
        if record is None and other is not None:
            raise IdempotencyConflict(other["batch_id"])
        if record is None:
            # An expired record may still be there; it no longer counts.
            await conn.execute(
                "DELETE FROM batch_idempotency "
                "WHERE owner_id = $1 AND api_surface = $2 AND idem_key = $3",
                owner_id,
                api_surface,
                key,
            )
            return None
        if record["request_digest"] != digest:
            raise IdempotencyConflict(record["batch_id"])
        row = await conn.fetchrow(
            f"SELECT {_BATCH_COLUMNS} FROM batch_jobs "
            "WHERE id = $1 AND user_id = $2 AND delete_requested_at IS NULL",
            record["batch_id"],
            owner_id,
        )
        if record["deleted_at"] is not None or row is None:
            raise IdempotencyTombstoned(record["batch_id"])
        return {**_batch_row(row), "replayed": True}

    async def _check_user_caps(
        self,
        conn: Any,
        user_id: str,
        *,
        max_active: int | None,
        max_queued: int | None,
        requested: int,
        max_per_hour: int | None = None,
    ) -> None:
        """Refuse admission past the user's caps; call under the admission lock."""
        if max_per_hour is not None:
            await _check_creates_per_hour(conn, user_id, max_per_hour)
        if max_active is None and max_queued is None:
            return
        usage = await conn.fetchrow(
            """
            SELECT
                count(*) FILTER (
                    WHERE status IN ('validating', 'in_progress', 'cancelling')
                       OR phase IN ('validating', 'sealing')
                ) AS active,
                COALESCE(sum(GREATEST(request_count - completed_count - failed_count
                                      - cancelled_count, 0)) FILTER (
                    WHERE status IN ('validating', 'in_progress', 'cancelling')
                      AND phase IN ('validating', 'runnable')
                ), 0) AS queued
            FROM batch_jobs
            WHERE user_id = $1 AND delete_requested_at IS NULL
            """,
            user_id,
        )
        if max_active is not None and usage["active"] >= max_active:
            raise BatchLimitExceeded("active_batches", limit=max_active, current=usage["active"])
        if max_queued is not None and usage["queued"] + requested > max_queued:
            raise BatchLimitExceeded(
                "queued_requests",
                limit=max_queued,
                current=int(usage["queued"]),
                requested=requested,
            )

    async def precheck_creates_per_hour(self, user_id: str, max_per_hour: int) -> None:
        """Refuse early when the user already created *max_per_hour* batches in the last hour.

        Without the admission lock, so before a create reads its body: the
        create transaction checks again, atomically.

        Raises:
            BatchLimitExceeded: ``batches_per_hour``, with ``retry_after``.
        """
        async with self._pool.acquire() as conn:
            await _check_creates_per_hour(conn, user_id, max_per_hour)

    async def count_active_batches(self, user_id: str) -> int:
        """Count a user's unfinished batches (validating, running, cancelling or sealing)."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM batch_jobs WHERE user_id = $1 "
                "AND delete_requested_at IS NULL "
                "AND (status IN ('validating', 'in_progress', 'cancelling') "
                "     OR phase IN ('validating', 'sealing'))",
                user_id,
            )

    async def has_batches(self, user_id: str) -> bool:
        """Whether a user has any batch the console lists (one not being deleted).

        An ``EXISTS`` over ``idx_batch_jobs_user``: it stops at the first row.
        """
        async with self._pool.acquire() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM batch_jobs WHERE user_id = $1 "
                    "AND delete_requested_at IS NULL)",
                    user_id,
                )
            )

    async def get_batch(
        self, batch_id: str, *, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """Fetch a batch row, or None when absent (or not *user_id*'s, when given)."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_BATCH_COLUMNS} FROM batch_jobs "
                "WHERE id = $1 AND ($2::text IS NULL OR user_id = $2) "
                "AND delete_requested_at IS NULL",
                batch_id,
                user_id,
            )
        return _batch_row(row) if row is not None else None

    async def list_batches(
        self,
        *,
        user_id: str | None,
        limit: int,
        after: str | None = None,
        before: str | None = None,
        status: str | None = None,
        query: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """List batches, newest first.

        Args:
            user_id: The owner; None lists every user's (administrators).
            limit: Page size.
            after: Id of the last batch of the previous page: return older
                ones. One that does not exist (any more), or is someone
                else's, ends the listing.
            before: Id of the first batch of the next page: return the newer
                ones just before it (still newest first).
            status: Only batches showing this status (:func:`display_status_sql`,
                the status the API and the console report), not the stored one.
            category: Only batches in this console category
                (:func:`display_category_sql`), applied before the page is cut;
                ``finished`` (``renderers.FINISHED``) for every category but
                ``processing``.
            query: Only batches whose id is exactly this, or whose console
                name contains it (case-insensitive, taken literally).

        Returns:
            Up to ``limit`` batch rows ordered by ``created_at DESC, id DESC``.
        """
        args: list[Any] = [user_id, limit, status]
        conditions = [
            "($1::text IS NULL OR j.user_id = $1)",
            "j.delete_requested_at IS NULL",
            f"($3::text IS NULL OR {display_status_sql('j')} = $3)",
        ]
        if category == FINISHED:
            conditions.append(f"{display_category_sql('j')} <> 'processing'")
        elif category:
            args.append(category)
            conditions.append(f"{display_category_sql('j')} = ${len(args)}")
        if query:
            args.extend([query, f"%{like_escape(query)}%"])
            conditions.append(
                f"(j.id = ${len(args) - 1} OR j.display_name ILIKE ${len(args)} ESCAPE '\\')"
            )
        order = "DESC"
        cursor = after if after is not None else before
        if cursor is not None:
            args.append(cursor)
            comparison = "<" if after is not None else ">"
            order = "DESC" if after is not None else "ASC"
            conditions.append(
                f"(j.created_at, j.id) {comparison} (SELECT created_at, id FROM batch_jobs "
                f"WHERE id = ${len(args)} AND ($1::text IS NULL OR user_id = $1))"
            )
        columns = ", ".join(f"j.{name.strip()}" for name in _BATCH_COLUMNS.split(","))
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {columns} FROM batch_jobs AS j WHERE {' AND '.join(conditions)} "
                f"ORDER BY j.created_at {order}, j.id {order} LIMIT $2",
                *args,
            )
        result = [_batch_row(row) for row in rows]
        if order == "ASC":
            result.reverse()
        return result

    async def batch_summary(self) -> list[dict[str, Any]]:
        """Per-user totals across every batch still stored (administrators).

        ``failed`` counts expired requests too, as each batch's
        ``request_counts`` does; ``expired`` is that part of it, so the console
        can show the two apart. ``cached_tokens`` is the part of
        ``prompt_tokens`` served from a prompt cache, summed over the batches
        that recorded it; ``cache_unrecorded_batches`` counts the ones stored
        before it was recorded. ``user_name`` and ``email`` are the owner's
        (the login name when the account has no display name), or None.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT j.user_id,
                       count(*) AS batches,
                       count(*) FILTER (
                           WHERE j.status IN ('validating', 'in_progress', 'cancelling')
                              OR j.phase IN ('validating', 'sealing')
                       ) AS active,
                       COALESCE(sum(j.request_count), 0) AS requests,
                       COALESCE(sum(j.completed_count), 0) AS completed,
                       COALESCE(sum(j.failed_count), 0) AS failed,
                       COALESCE(sum(j.cancelled_count), 0) AS cancelled,
                       COALESCE(sum(j.expired_count), 0) AS expired,
                       COALESCE(sum(j.cost_usd), 0) AS cost_usd,
                       COALESCE(sum(j.prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(sum(j.completion_tokens), 0) AS completion_tokens,
                       COALESCE(sum(j.unknown_cost_count), 0) AS unknown_cost_attempts,
                       COALESCE(sum(j.cache_read_tokens), 0) AS cached_tokens,
                       count(*) FILTER (WHERE j.cache_read_tokens IS NULL)
                           AS cache_unrecorded_batches,
                       max(j.created_at) AS last_created_at,
                       max(COALESCE(NULLIF(u.user_name, ''), u.login_name)) AS user_name,
                       max(u.email) AS email
                FROM batch_jobs AS j
                LEFT JOIN users AS u ON u.id = j.user_id
                WHERE j.delete_requested_at IS NULL
                GROUP BY j.user_id
                ORDER BY max(j.created_at) DESC
                """
            )
        return [
            {
                "user_id": row["user_id"],
                "batches": row["batches"],
                "active": row["active"],
                "requests": int(row["requests"]),
                "completed": int(row["completed"]),
                "failed": int(row["failed"]),
                "cancelled": int(row["cancelled"]),
                "expired": int(row["expired"]),
                "cost_usd": float(row["cost_usd"] or 0),
                "prompt_tokens": int(row["prompt_tokens"]),
                "completion_tokens": int(row["completion_tokens"]),
                "unknown_cost_attempts": int(row["unknown_cost_attempts"]),
                "cached_tokens": int(row["cached_tokens"]),
                "cache_unrecorded_batches": int(row["cache_unrecorded_batches"]),
                "last_created_at": row["last_created_at"],
                "user_name": row["user_name"],
                "email": row["email"],
            }
            for row in rows
        ]

    async def user_labels(self, user_ids: list[str]) -> dict[str, dict[str, str | None]]:
        """The display name and email of each of *user_ids* that has an account.

        The name is the account's display name, else its login name; either
        value may be None. Ids with no account are left out.
        """
        if not user_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, COALESCE(NULLIF(user_name, ''), login_name) AS user_name, email "
                "FROM users WHERE id = ANY($1::text[])",
                list(dict.fromkeys(user_ids)),
            )
        return {row["id"]: {"user_name": row["user_name"], "email": row["email"]} for row in rows}

    async def retryable_failed_items(
        self, batch_id: str, codes: frozenset[str]
    ) -> tuple[list[dict[str, Any]], int]:
        """Return a batch's failed requests a new attempt may pass, in order.

        A request whose error code is in *codes* is retryable; every other
        failed request is skipped, because it would fail the same way or never
        ran (:mod:`serving.batch.dispatch`).

        Args:
            batch_id: The source batch.
            codes: The item error codes worth another attempt.

        Returns:
            ``(items, skipped)``: the retryable items as
            ``{"custom_id", "model_id", "request", "bytes"}`` in submission
            order (``bytes`` is the size of the request's stored JSON), and how
            many of the batch's failed items are not among them.
        """
        error_codes = sorted(codes)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(_RETRYABLE_ITEMS_SQL, batch_id, error_codes)
            skipped = await conn.fetchval(_NON_RETRYABLE_FAILED_COUNT_SQL, batch_id, error_codes)
        items: list[dict[str, Any]] = []
        decoded = 0
        for row in rows:
            size = len(row["request"] or "")
            items.append(
                {
                    "custom_id": row["custom_id"],
                    "model_id": row["model_id"],
                    "request": _load_json(row["request"]),
                    "bytes": size,
                }
            )
            decoded += size
            if decoded >= _CONTENT_YIELD_BYTES:
                decoded = 0
                await asyncio.sleep(0)
        return items, skipped or 0

    async def result_page(
        self,
        batch_id: str,
        *,
        max_bytes: int,
        after: int = 0,
        limit: int = 200,
        statuses: frozenset[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """A page of a batch's results in submission order, bounded by count and by size.

        Up to *limit* items after *after* (only those in *statuses*, when
        given), and no more of them than fit in *max_bytes* of their stored
        JSON text -- always one at least, however large. A result can be
        megabytes (an embeddings list), so a page by count alone could fetch
        gigabytes at once; here the database measures and cuts the page
        before it is sent (see :data:`_RESULT_SIZES_SQL`).

        A row is ``id, custom_id, status, status_code, response_text, error,
        prompt_tokens, completion_tokens, cost_usd, request_id, completed_at,
        usage, cost_status, attempts, model_id, bytes``. The response is left
        as its stored JSON text under ``response_text``, for the caller to
        pass on (:func:`raw_response`) or to decode one item at a time
        (:func:`load_response`), and ``bytes`` is the size of the item's
        stored text.

        Returns:
            ``(rows, more)``: the rows, and whether the batch has items after
            the last one returned.
        """
        rows, more = await self._sized_page(
            _RESULT_SIZES_SQL, _RESULT_PAGE_SQL, batch_id, after, statuses, limit, max_bytes
        )
        return [_raw_result_row(row) for row in rows], more

    async def cancel_batch(
        self, batch_id: str, *, user_id: str | None = None
    ) -> dict[str, Any] | None:
        """Cancel a validating or in-progress batch.

        The batch becomes ``cancelling`` and its queued items ``cancelled``;
        items already running finish, and the batch is finalized as soon as
        none is left (at once when none was running). A batch being validated
        is cancelled by its validator (or the sweep) without running anything.
        A batch in any other status, or already sealing, is left as it is: a
        cancel is idempotent and never changes a result already fixed.

        Returns:
            The batch row as it now stands, or None when absent (or not
            *user_id*'s, when given).
        """
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT status, phase FROM batch_jobs "
                "WHERE id = $1 AND ($2::text IS NULL OR user_id = $2) "
                "AND delete_requested_at IS NULL FOR NO KEY UPDATE",
                batch_id,
                user_id,
            )
            if row is None:
                return None
            if row["status"] in ("validating", "in_progress") and row["phase"] in (
                PHASE_VALIDATING,
                PHASE_RUNNABLE,
            ):
                await conn.execute(
                    "UPDATE batch_jobs SET status = 'cancelling', cancelling_at = now() "
                    "WHERE id = $1",
                    batch_id,
                )
                await self._settle(conn, batch_id, "cancelling")
            batch = await conn.fetchrow(
                f"SELECT {_BATCH_COLUMNS} FROM batch_jobs WHERE id = $1", batch_id
            )
        return _batch_row(batch)

    async def delete_batch(self, batch_id: str, *, user_id: str | None = None) -> bool:
        """Delete a batch with no live upstream call, including its items.

        Scoped to *user_id* when given. The batch's immutable
        model ids are read first, then their claim/heartbeat advisory locks are
        taken in sorted order before the batch is locked and rechecked. A
        heartbeat therefore waits rather than skipping an item lock and losing
        a renewal.

        Its idempotency records become tombstones, and the batch is marked
        deleted, hidden from every lookup. Its items are then deleted a slice at
        a time, each slice a transaction of its own that holds no model lock
        (see :meth:`_delete_item_slice`), and the batch last, for a few seconds
        at most (:meth:`_delete_marked`). While a download is reading the batch
        the rows stay until the sweep can remove them; the sweep also finishes
        a deletion cut short or not done in that time. Nothing is ever
        re-created for a deleted batch.

        Raises:
            BatchDeleteInProgress: At least one item has an unexpired running
                lease and may still be making an upstream call.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT model_ids FROM batch_jobs "
                "WHERE id = $1 AND ($2::text IS NULL OR user_id = $2) "
                "AND delete_requested_at IS NULL",
                batch_id,
                user_id,
            )
            if row is None:
                return False
            # model_ids is intentionally ordinary, queryable JSONB rather than
            # an opaque NUL envelope (model ids also live in a text column).
            model_ids = _load_plain_json(row["model_ids"])
            if not isinstance(model_ids, list) or not all(
                isinstance(model_id, str) for model_id in model_ids
            ):
                raise RuntimeError(f"Batch {batch_id!r} has invalid model_ids.")
            for model_id in sorted(set(model_ids)):
                await conn.execute(_CLAIM_LOCK_SQL, _CLAIM_LOCK_CLASS, model_id)
            found = await conn.fetchrow(
                "SELECT id FROM batch_jobs "
                "WHERE id = $1 AND ($2::text IS NULL OR user_id = $2) "
                "AND delete_requested_at IS NULL FOR UPDATE",
                batch_id,
                user_id,
            )
            if found is None:
                return False
            live = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM batch_items "
                "WHERE batch_id = $1 AND status = 'running' "
                "AND lease_expires_at > clock_timestamp())",
                batch_id,
            )
            if live:
                raise BatchDeleteInProgress(batch_id)
            await conn.execute(
                """
                UPDATE batch_idempotency
                SET deleted_at = now(),
                    expires_at = GREATEST(COALESCE(expires_at, now()),
                                          now() + make_interval(secs => $2))
                WHERE batch_id = $1
                """,
                batch_id,
                float(IDEMPOTENCY_RETENTION_SECONDS),
            )
            await conn.execute(
                "DELETE FROM batch_webhook_events WHERE batch_id = $1 AND status = 'pending'",
                batch_id,
            )
            # The stored-request copy this batch adopted goes with it; the
            # collector removes its bytes once nothing pins or reads them.
            await conn.execute(
                "UPDATE batch_files SET deleted_at = now() "
                "WHERE adopted_by_batch_id = $1 AND deleted_at IS NULL",
                batch_id,
            )
            # So do its output and error files (manifests, no bytes): hidden now,
            # not when the rows are finally removed, which a download or a large
            # batch can put off. A sealer publishing new ones checks the mark
            # under this batch's lock.
            await conn.execute(
                "UPDATE batch_files SET deleted_at = now() "
                "WHERE batch_id = $1 AND kind IN ('output', 'error') AND deleted_at IS NULL",
                batch_id,
            )
            reading = await conn.fetchval(
                "SELECT (SELECT read_lease_until > clock_timestamp() FROM batch_jobs WHERE id = $1) "
                "OR EXISTS (SELECT 1 FROM batch_read_leases "
                "WHERE batch_id = $1 AND expires_at > clock_timestamp())",
                batch_id,
            )
            result = await conn.execute(
                "UPDATE batch_jobs SET delete_requested_at = now() WHERE id = $1", batch_id
            )
        if _rowcount(result) == 0:
            return False
        if not reading:
            # Not in the transaction above: a model's claims and heartbeats
            # wait on the locks it held, and the rows can take long to delete.
            await self._delete_marked(batch_id)
        return True

    async def _delete_marked(self, batch_id: str) -> None:
        """Delete a batch marked deleted: its items a slice at a time, then itself.

        It stops after ``_DELETE_INLINE_SECONDS``, one slice at least: a batch
        of tens of thousands of items takes a hundred slices or more, longer
        than the request deleting it should wait. The sweep purges what is
        left, as it does a batch whose deletion waited for a download, or
        whose slice failed: what was deleted stays deleted, and the deletion
        itself is already committed.
        """
        deadline = time.monotonic() + _DELETE_INLINE_SECONDS
        try:
            async with self._pool.acquire() as conn:
                while True:
                    async with conn.transaction():
                        if not await conn.fetchval(
                            "SELECT TRUE FROM batch_jobs WHERE id = $1 FOR UPDATE", batch_id
                        ):
                            return
                        if not await self._delete_item_slice(conn, batch_id):
                            await conn.execute("DELETE FROM batch_jobs WHERE id = $1", batch_id)
                            return
                    if time.monotonic() >= deadline:
                        return
        except Exception:
            logger.warning(
                "batch %s: deleting its items failed; the sweep will finish",
                batch_id,
                extra={"event": "batch_delete_failed"},
                exc_info=True,
            )

    async def delete_user_batches(self, user_id: str) -> int:
        """Delete every batch of a user, and everything else batch inference holds for them.

        Used by the admin hard-delete flow: the stored requests and results,
        uploaded files, idempotency records, webhook settings and undelivered
        events are the user's data, owned by neither the operational nor the
        log store. A worker still holding one of these batches finds it gone:
        every write it attempts is fenced on the rows this removes, so nothing
        is re-created.

        Deleted a slice at a time, each slice a transaction of its own under
        the user's admission lock: one batch can hold tens of thousands of
        large results, more than a single statement deletes within the
        statement timeout, and a statement that times out undoes everything it
        did. What a failed run deleted stays deleted, and running it again goes
        on from there. The account is already marked for deletion, so nothing
        new is stored for it meanwhile.

        Returns:
            The number of batches deleted.
        """
        deleted = 0
        async with self._pool.acquire() as conn:
            while True:
                batch_id = await conn.fetchval(
                    "SELECT id FROM batch_jobs WHERE user_id = $1 ORDER BY id LIMIT 1",
                    user_id,
                )
                if batch_id is None:
                    break
                deleted += await self._erase_batch(conn, user_id, batch_id)
            for statement in (
                "DELETE FROM batch_files WHERE user_id = $1",
                "DELETE FROM batch_idempotency WHERE owner_id = $1",
                # The webhook before its events: removing it waits for
                # any transaction still writing an event under it.
                "DELETE FROM batch_webhooks WHERE user_id = $1",
                "DELETE FROM batch_webhook_events WHERE user_id = $1",
                "DELETE FROM batch_user_state WHERE user_id = $1",
            ):
                async with conn.transaction():
                    await conn.execute(_CLAIM_LOCK_SQL, _USER_ADMISSION_LOCK_CLASS, user_id)
                    await conn.execute(statement, user_id)
        return deleted

    async def _erase_batch(self, conn: Any, user_id: str, batch_id: str) -> int:
        """Delete one batch of a user being erased: its items a slice at a time, then itself.

        Each slice locks the batch row first, as a worker's write does before
        its item, so the two never wait on each other in a cycle.

        Returns:
            1 when the batch was deleted, 0 when it was already gone.
        """
        while True:
            async with conn.transaction():
                await conn.execute(_CLAIM_LOCK_SQL, _USER_ADMISSION_LOCK_CLASS, user_id)
                if not await conn.fetchval(
                    "SELECT TRUE FROM batch_jobs WHERE id = $1 AND user_id = $2 FOR UPDATE",
                    batch_id,
                    user_id,
                ):
                    return 0
                if await self._delete_item_slice(conn, batch_id):
                    continue
                result = await conn.execute("DELETE FROM batch_jobs WHERE id = $1", batch_id)
                return _rowcount(result)

    @staticmethod
    async def _delete_item_slice(conn: Any, batch_id: str) -> bool:
        """Delete one slice of a batch's items; return whether more may be left.

        One statement deleting every item of a batch, cascading to tens of
        thousands of large results, can outlast the pool's command timeout,
        and a statement that times out undoes everything it did.
        """
        result = await conn.execute(_DELETE_ITEM_SLICE_SQL, batch_id, _ERASE_ITEMS_PER_STATEMENT)
        return _rowcount(result) >= _ERASE_ITEMS_PER_STATEMENT

    # -- worker ------------------------------------------------------------------

    async def active_models(self) -> list[str]:
        """Return the models of every batch that items may be claimed from now, sorted."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT DISTINCT m.model_id
                FROM batch_jobs AS j
                CROSS JOIN LATERAL jsonb_array_elements_text(j.model_ids) AS m(model_id)
                WHERE {_claimable_job_sql("j")}
                ORDER BY m.model_id
                """
            )
        return [row["model_id"] for row in rows]

    async def has_queued_items(self, model_id: str) -> bool:
        """Whether any item of *model_id* is queued, due now or later.

        Read right after a claim, so the items just claimed are not counted: it
        says whether the model has batch work left besides them. An item waiting
        for a retry, or in a paused batch, counts, so the answer errs toward
        more work. Items staged for a batch that expired while it was still
        being validated do not count: they never run.
        """
        async with self._pool.acquire() as conn:
            return bool(await conn.fetchval(_HAS_QUEUED_ITEMS_SQL, model_id))

    async def claim_items(
        self,
        *,
        model_id: str,
        worker_id: str,
        limit: int,
        max_running: int,
        lease_seconds: int,
        user_rooms: dict[str, int] | None = None,
        exclude_ids: list[int] | None = None,
        exclude_targets: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Claim up to *limit* items of one model for *worker_id*.

        Holding the model's advisory lock, counts the model's running items
        whose lease is live across the deployment and claims at most
        ``max_running`` minus that many. Users take turns, then their batches
        (see :data:`_CLAIM_CANDIDATES_SQL`).

        ``user_rooms`` caps what a user named in it gets, by the claimant's
        own count of how many more of that user's items it may run: a user at
        0 is skipped, so the claimant is not handed work it can only give
        back. A user not named in it is not capped here.

        ``exclude_ids`` are items the claimant is running itself: never claimed,
        not even once their lease has run out, so a worker whose heartbeat
        lapsed never starts a second run of an item it is still running.

        ``exclude_targets`` are targets whose batches give nothing: those the
        claimant could only hand back, their routes paused.

        A claimed item becomes ``running`` under a lease of *lease_seconds*,
        with its attempt counted and an attempt record opened; an item taken
        back from a worker whose lease ran out has that worker's attempt
        closed as abandoned. Each batch it came from is marked claimed and
        moves from ``validating`` to ``in_progress``. The batches are locked
        and re-checked first, so a batch cancelled, failed, paused, deleted or
        sealing meanwhile gives nothing.

        Returns:
            The claimed items, in claim order: ``id, batch_id, custom_id,
            model_id, request, attempts`` (counting this one), ``attempt_seq``
            (the fencing token for this attempt), ``error`` (the previous
            attempt's, or None), and the batch's ``user_id``, ``key_hash``,
            ``api_surface``, ``target``, ``protocol_profile`` and
            ``expires_at`` (when it stops starting requests; None when it
            never does).
        """
        if limit <= 0 or max_running <= 0:
            return []
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(_CLAIM_LOCK_SQL, _CLAIM_LOCK_CLASS, model_id)
            # A separate statement, so its snapshot includes every claim that
            # committed before this transaction got the lock.
            live = await conn.fetchval(
                "SELECT count(*) FROM batch_items "
                "WHERE model_id = $1 AND status = 'running' AND lease_expires_at > now()",
                model_id,
            )
            room = min(limit, max_running - live)
            if room <= 0:
                return []
            rooms = user_rooms or {}
            candidates = await conn.fetch(
                _CLAIM_CANDIDATES_SQL,
                model_id,
                room,
                list(rooms),
                [max(0, int(value)) for value in rooms.values()],
                [int(item_id) for item_id in exclude_ids or ()],
                list(exclude_targets or ()),
            )
            if not candidates:
                return []
            owners = {
                row["id"]: row
                for row in await conn.fetch(
                    _CLAIM_LOCK_BATCHES_SQL, sorted({row["batch_id"] for row in candidates})
                )
            }
            if not owners:
                return []
            candidate_ids = [row["id"] for row in candidates if row["batch_id"] in owners]
            abandoned = await conn.fetch(_CLAIM_EXPIRED_SQL, candidate_ids)
            if abandoned:
                await self._abandon_attempts(
                    conn, [(row["id"], row["attempt_seq"]) for row in abandoned]
                )
            claimed = await conn.fetch(
                _CLAIM_ITEMS_SQL,
                candidate_ids,
                worker_id,
                float(lease_seconds),
                list(owners),
                model_id,
            )
            if not claimed:
                return []
            await conn.execute(
                _OPEN_ATTEMPTS_SQL,
                [row["id"] for row in claimed],
                [row["attempt_seq"] for row in claimed],
                [row["batch_id"] for row in claimed],
                [worker_id] * len(claimed),
            )
            order = {row["id"]: position for position, row in enumerate(candidates)}
            served = sorted(claimed, key=lambda row: order[row["id"]])
            # Whoever got the last slot of this claim goes last next time: a
            # user (and a batch) is placed in the service order by the
            # position of its last item served here.
            last_batch: dict[str, int] = {}
            last_user: dict[str, int] = {}
            for position, row in enumerate(served):
                last_batch[row["batch_id"]] = position
                last_user[owners[row["batch_id"]]["user_id"]] = position
            batches_in_order = sorted(last_batch, key=last_batch.__getitem__)
            users_in_order = sorted(last_user, key=last_user.__getitem__)
            seqs = sorted(
                row["seq"]
                for row in await conn.fetch(
                    _NEXT_SEQ_SQL, len(batches_in_order) + len(users_in_order)
                )
            )
            await conn.execute(
                _CLAIM_TOUCH_BATCHES_SQL,
                batches_in_order,
                seqs[: len(batches_in_order)],
            )
            await conn.execute(
                _CLAIM_TOUCH_USERS_SQL,
                *_users_in_lock_order(users_in_order, seqs[len(batches_in_order) :]),
            )
        return [
            {
                "id": row["id"],
                "batch_id": row["batch_id"],
                "custom_id": row["custom_id"],
                "model_id": row["model_id"],
                "request": _load_json(row["request"]),
                "attempts": row["attempts"],
                "attempt_seq": row["attempt_seq"],
                "error": _load_json(row["error"]),
                "user_id": owners[row["batch_id"]]["user_id"],
                "key_hash": owners[row["batch_id"]]["key_hash"],
                "api_surface": owners[row["batch_id"]]["api_surface"],
                "target": owners[row["batch_id"]]["target"],
                "protocol_profile": owners[row["batch_id"]]["protocol_profile"],
                "expires_at": owners[row["batch_id"]]["expires_at"],
            }
            for row in served
        ]

    async def _abandon_attempts(self, conn: Any, attempts: list[tuple[int, int]]) -> None:
        """Close attempts whose worker vanished: unknown cost once dispatched."""
        if not attempts:
            return
        rows = await conn.fetch(
            """
            UPDATE batch_attempts AS a
            SET outcome = 'abandoned', finished_at = now(),
                cost_status = CASE WHEN a.dispatched_at IS NULL THEN 'not_billed'
                                   ELSE 'unknown' END
            FROM unnest($1::bigint[], $2::int[]) AS t(item_id, attempt_no)
            WHERE a.item_id = t.item_id AND a.attempt_no = t.attempt_no AND a.outcome IS NULL
            RETURNING a.item_id, a.batch_id, a.cost_status
            """,
            [item_id for item_id, _ in attempts],
            [attempt_no for _, attempt_no in attempts],
        )
        unknown = [row for row in rows if row["cost_status"] == "unknown"]
        if not unknown:
            return
        await conn.execute(
            "UPDATE batch_items SET cost_status = 'unknown' WHERE id = ANY($1::bigint[])",
            [row["item_id"] for row in unknown],
        )
        per_batch: dict[str, int] = {}
        for row in unknown:
            per_batch[row["batch_id"]] = per_batch.get(row["batch_id"], 0) + 1
        for batch_id, count in sorted(per_batch.items()):
            await conn.execute(
                "UPDATE batch_jobs SET unknown_cost_count = unknown_cost_count + $2 WHERE id = $1",
                batch_id,
                count,
            )

    async def heartbeat(self, *, worker_id: str, item_ids: list[int], lease_seconds: int) -> int:
        """Extend the leases of the items still running under *worker_id*'s claim.

        Claims and heartbeats share the per-model advisory lock, so a claimant
        cannot count an old committed lease as expired while its renewal is
        still uncommitted. Multi-model heartbeats take those locks in sorted
        order. An item another transaction has locked is skipped rather than
        waited for.

        Returns:
            The number of leases extended.
        """
        if not item_ids:
            return 0
        async with self._pool.acquire() as conn, conn.transaction():
            models = await conn.fetch(
                "SELECT DISTINCT model_id FROM batch_items "
                "WHERE id = ANY($1::bigint[]) ORDER BY model_id",
                list(item_ids),
            )
            for model_id in sorted({row["model_id"] for row in models}):
                await conn.execute(_CLAIM_LOCK_SQL, _CLAIM_LOCK_CLASS, model_id)
            result = await conn.execute(
                """
                UPDATE batch_items
                SET lease_expires_at = clock_timestamp() + make_interval(secs => $3)
                WHERE id IN (
                    SELECT id FROM batch_items
                    WHERE id = ANY($2::bigint[]) AND status = 'running' AND claimed_by = $1
                      AND lease_expires_at > clock_timestamp()
                    ORDER BY id
                    FOR NO KEY UPDATE SKIP LOCKED
                )
                """,
                worker_id,
                list(item_ids),
                float(lease_seconds),
            )
        return _rowcount(result)

    async def mark_dispatched(self, *, item_id: int, worker_id: str, attempt: int) -> bool:
        """Record that an attempt's upstream call is about to begin.

        From here on, an attempt that never reports back has an unknown cost
        rather than none. An expired claim cannot start a new upstream call,
        even before another worker has taken it over.
        """
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE batch_attempts SET dispatched_at = now()
                WHERE item_id = $1 AND attempt_no = $3 AND outcome IS NULL
                  AND EXISTS (SELECT 1 FROM batch_items
                              WHERE id = $1 AND status = 'running' AND claimed_by = $2
                                AND attempt_seq = $3 AND lease_expires_at > clock_timestamp())
                """,
                item_id,
                worker_id,
                attempt,
            )
        return _rowcount(result) > 0

    async def complete_item(
        self,
        *,
        item_id: int,
        worker_id: str,
        attempt: int,
        response: dict[str, Any] | EncodedResponse | None,
        error: dict[str, Any] | None,
        status_code: int | None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        cost_usd: float | None = None,
        request_id: str | None = None,
        usage: dict[str, Any] | None = None,
        cost_status: str | None = None,
        max_result_bytes: int | None = None,
        cached_tokens: int | None = None,
        max_batch_result_bytes: int | None = None,
    ) -> bool:
        """Record an item's final outcome: ``completed`` without *error*, else ``failed``.

        In the same transaction the attempt is closed with what it was billed,
        the batch counts the item as completed or failed, adds the attempt's
        known cost and tokens (an unknown cost is counted as unknown, never as
        zero), and settles.

        Args:
            attempt: The item's ``attempt_seq`` at the claim (its fencing token).
            response: The response to store, decoded or encoded already
                (:func:`encode_response`); either way the column receives the
                same text.
            cost_status: ``billed`` (``cost_usd`` was charged), ``not_billed``
                or ``unknown``. Derived when None: billed with a cost, else
                unknown for a success and not billed for an error.
            max_result_bytes: A response larger than this, serialized, is not
                stored: the item fails with ``result_too_large`` instead (its
                cost still counts).
            cached_tokens: Of *prompt_tokens*, those the upstream served from
                its prompt cache; None when it reported none. Added to the
                batch's ``cache_read_tokens``, which stays NULL for a batch
                stored before that column.
            max_batch_result_bytes: What the batch's responses may come to in
                all, serialized (see :meth:`result_budget_spent`). A response
                that does not fit is not stored: the item fails with
                ``result_too_large`` (its cost still counts), and once that
                failure is committed the batch's budget counts as spent from
                then on, whatever a later write does. The count changes only
                once a write commits: one the claim guard refuses, or one
                rolled back or cancelled, leaves it as it was.
                This process's completions of one batch judge the budget one
                at a time, each after the previous one's outcome is counted.

        Returns:
            False, changing nothing, when the item is no longer running under
            this worker's claim at this attempt (its lease was lost, or the
            batch was deleted).
        """
        # A NaN would make the batch's running total NaN for good.
        if cost_usd is not None and not math.isfinite(cost_usd):
            cost_usd = None
        if cost_status is None:
            if cost_usd is not None:
                cost_status = "billed"
            else:
                cost_status = "unknown" if error is None else "not_billed"
        if cost_status == "unknown":
            cost_usd = None
        stored_response = (
            response.text if isinstance(response, EncodedResponse) else _dump_json(response)
        )
        if (
            max_result_bytes is not None
            and stored_response is not None
            and _utf8_size(stored_response) > max_result_bytes
        ):
            stored_response = None
            response = None
            error = {
                "code": "result_too_large",
                "message": f"The response exceeds the batch result limit of {max_result_bytes} bytes.",
                "status": 500,
            }
            status_code = 500
        budget = int(max_batch_result_bytes or 0)
        judged = stored_response is not None and budget > 0
        budget_batch = await self._item_batch_id(item_id) if judged else None
        # The batch's budget count is judged, written and published in one turn
        # per batch in this process: the next completion of the batch judges
        # only after this one's outcome is published (or dropped), and the
        # count, which the scheduler also reads, only ever holds what has
        # committed. Another process keeps a count of its own (see
        # result_budget_spent); the batch's row lock orders them in the database.
        async with self._budget_turn(budget_batch):
            publish: _ResultCount | None = None
            try:
                async with self._pool.acquire() as conn, conn.transaction():
                    if judged:
                        locked = await conn.fetchrow(_LOCK_ITEM_BATCH_SQL, item_id)
                        if locked is not None:
                            count = await self._result_count(conn, locked["id"])
                            if count.spent or count.stored + len(stored_response) > budget:
                                # Once this failure commits, the budget is spent.
                                publish = _ResultCount(count.stored, spent=True)
                                stored_response = None
                                response = None
                                error = {
                                    "code": "result_too_large",
                                    "message": RESULT_BUDGET_SPENT_MESSAGE.format(budget=budget)
                                    + ".",
                                    "status": 500,
                                }
                                status_code = 500
                            else:
                                publish = _ResultCount(count.stored + len(stored_response), False)
                    status = "completed" if error is None else "failed"
                    batch = await self._guarded_item_write(
                        conn,
                        _COMPLETE_ITEM_SQL,
                        item_id,
                        worker_id,
                        attempt,
                        status,
                        stored_response,
                        _dump_json(error),
                        status_code,
                        prompt_tokens,
                        completion_tokens,
                        cost_usd,
                        request_id,
                        _dump_json(usage),
                        cost_status,
                    )
                    if batch is None:
                        # Another claim owns the item now: this write changed
                        # nothing, so neither does it change the count.
                        return False
                    batch_id, batch_status, _owner = batch
                    await conn.execute(
                        _CLOSE_ATTEMPT_SQL,
                        item_id,
                        attempt,
                        "succeeded" if error is None else "failed",
                        status_code,
                        request_id,
                        _dump_json(usage),
                        cost_usd,
                        cost_status,
                        _dump_json(error),
                    )
                    await conn.execute(
                        """
                        UPDATE batch_jobs
                        SET completed_count = completed_count + $2,
                            failed_count = failed_count + $3,
                            cost_usd = cost_usd + $4,
                            prompt_tokens = prompt_tokens + $5,
                            completion_tokens = completion_tokens + $6,
                            unknown_cost_count = unknown_cost_count + $7,
                            cache_read_tokens = cache_read_tokens + $8
                        WHERE id = $1
                        """,
                        batch_id,
                        int(error is None),
                        int(error is not None),
                        float(cost_usd or 0.0),
                        int(prompt_tokens or 0),
                        int(completion_tokens or 0),
                        int(cost_status == "unknown"),
                        int(cached_tokens or 0),
                    )
                    await self._settle(conn, batch_id, batch_status)
            except BaseException:
                # Rolled back, cancelled, or a commit whose outcome is unknown:
                # nothing is published. What committed before stays counted
                # (a spent budget stays spent); only the stored size, which
                # this write may have changed, is read again by the next
                # completion that judges the batch.
                if budget_batch is not None:
                    self._forget_stored_size(budget_batch)
                raise
            if publish is not None:
                self._set_result_count(budget_batch, publish)
        return True

    def result_budget_spent(self, batch_id: str, budget: int) -> bool:
        """Whether a batch's responses have used up *budget* bytes, as far as this process knows.

        The count is this process's own: what the batch's responses already
        stored take up when the process first needs it (their stored size,
        read once, and whether a stored failure says the budget was spent),
        then the serialized size of every response it stores -- each counted
        once its write has committed, never while it is in flight. Once a
        response that did not fit has its failure committed, the budget is
        spent for good: a later write that fails or is cancelled does not
        reopen it. False for a batch it has no count for yet. Several
        processes count apart, so between them a batch may store up to that
        many budgets.
        """
        count = self._result_counts.get(batch_id)
        return count is not None and (count.spent or count.stored >= budget)

    async def _result_count(self, conn: Any, batch_id: str) -> _ResultCount:
        """The batch's result budget count, read from its rows the first time.

        Read under the batch's row lock, so from committed rows only: the
        stored responses' size, and whether a failure says the budget was
        spent (see RESULT_BUDGET_SPENT_MESSAGE).
        """
        count = self._result_counts.get(batch_id)
        if count is None:
            row = await conn.fetchrow(
                """
                SELECT COALESCE(sum(pg_column_size(response)), 0) AS stored,
                       COALESCE(bool_or(status = 'failed'
                                        AND error->>'code' = 'result_too_large'
                                        AND error->>'message' LIKE $2), FALSE) AS spent
                FROM batch_items
                WHERE batch_id = $1 AND (response IS NOT NULL OR status = 'failed')
                """,
                batch_id,
                _RESULT_BUDGET_SPENT_PATTERN,
            )
            count = _ResultCount(int(row["stored"] or 0), bool(row["spent"]))
            self._set_result_count(batch_id, count)
        return count

    async def _item_batch_id(self, item_id: int) -> str | None:
        """The batch an item belongs to (which never changes), or None when it is gone."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval("SELECT batch_id FROM batch_items WHERE id = $1", item_id)

    @contextlib.asynccontextmanager
    async def _budget_turn(self, batch_id: str | None) -> AsyncIterator[None]:
        """Take the batch's turn to judge and publish its result budget in this process.

        Held from before the completion's transaction until its outcome is
        published, so the batch's next completion here never judges a count
        that a committed write has not reached yet. No turn without a batch.
        """
        if batch_id is None:
            yield
            return
        turn = self._budget_turns.get(batch_id)
        if turn is None:
            turn = self._budget_turns[batch_id] = _BudgetTurn()
        turn.users += 1
        try:
            async with turn.lock:
                yield
        finally:
            turn.users -= 1
            if turn.users == 0:
                del self._budget_turns[batch_id]

    def _set_result_count(self, batch_id: str, count: _ResultCount) -> None:
        """Set a batch's budget count, as its most recently used; forget the oldest past the cap."""
        self._result_counts.pop(batch_id, None)
        self._result_counts[batch_id] = count
        while len(self._result_counts) > _RESULT_BYTES_TRACKED:
            self._result_counts.popitem(last=False)

    def _forget_stored_size(self, batch_id: str) -> None:
        """Drop a batch's stored size, which a write of unknown outcome may have changed.

        A spent budget is kept as it is: it was committed, and stays spent
        whatever a later write did.
        """
        count = self._result_counts.get(batch_id)
        if count is not None and not count.spent:
            del self._result_counts[batch_id]

    async def retry_item(
        self,
        *,
        item_id: int,
        worker_id: str,
        attempt: int,
        next_attempt_at: datetime,
        error: dict[str, Any],
        cost_usd: float | None = None,
        cost_status: str | None = None,
        status_code: int | None = None,
        request_id: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> bool:
        """Queue an item again after a retryable failure, keeping *error* as its last.

        The attempt stays counted and is closed with what it was billed. The
        batch settles in the same transaction, so the item of a batch
        cancelled, failed or expired meanwhile takes the batch's verdict
        instead of running again.

        Returns:
            False, changing nothing, when the item is no longer running under
            this worker's claim at this attempt.
        """
        if cost_usd is not None and not math.isfinite(cost_usd):
            cost_usd = None
        if cost_status is None:
            cost_status = "billed" if cost_usd is not None else "not_billed"
        if cost_status == "unknown":
            cost_usd = None
        async with self._pool.acquire() as conn, conn.transaction():
            batch = await self._guarded_item_write(
                conn,
                _RETRY_ITEM_SQL,
                item_id,
                worker_id,
                attempt,
                next_attempt_at,
                _dump_json(error),
                cost_usd,
                cost_status,
            )
            if batch is None:
                return False
            batch_id, batch_status, _owner = batch
            await conn.execute(
                _CLOSE_ATTEMPT_SQL,
                item_id,
                attempt,
                "retry",
                status_code,
                request_id,
                _dump_json(usage),
                cost_usd,
                cost_status,
                _dump_json(error),
            )
            if cost_usd or cost_status == "unknown":
                await conn.execute(
                    "UPDATE batch_jobs SET cost_usd = cost_usd + $2, "
                    "unknown_cost_count = unknown_cost_count + $3 WHERE id = $1",
                    batch_id,
                    float(cost_usd or 0.0),
                    int(cost_status == "unknown"),
                )
            await self._settle(conn, batch_id, batch_status)
        return True

    async def release_item(
        self,
        *,
        item_id: int,
        worker_id: str,
        attempt: int,
        next_attempt_at: datetime | None = None,
        dispatched: bool = False,
    ) -> bool:
        """Queue an item again without spending its attempt (the claim is handed back).

        Args:
            item_id: The item.
            worker_id: The claiming worker.
            attempt: The item's ``attempt_seq`` at the claim.
            next_attempt_at: When it may be claimed again; None for at once.
            dispatched: The attempt's upstream call had begun (a stop that
                cancelled it): its cost is unknown, and recorded as such.

        Returns:
            False, changing nothing, when the item is no longer running under
            this worker's claim at this attempt.
        """
        cost_status = "unknown" if dispatched else "not_billed"
        async with self._pool.acquire() as conn, conn.transaction():
            batch = await self._guarded_item_write(
                conn,
                _RELEASE_ITEM_SQL,
                item_id,
                worker_id,
                attempt,
                next_attempt_at,
                cost_status,
            )
            if batch is None:
                return False
            batch_id, batch_status, _owner = batch
            await conn.execute(
                _CLOSE_ATTEMPT_SQL,
                item_id,
                attempt,
                "abandoned" if dispatched else "released",
                None,
                None,
                None,
                None,
                cost_status,
                None,
            )
            if dispatched:
                await conn.execute(
                    "UPDATE batch_jobs SET unknown_cost_count = unknown_cost_count + 1 "
                    "WHERE id = $1",
                    batch_id,
                )
            await self._settle(conn, batch_id, batch_status)
        return True

    async def fail_batch(self, batch_id: str, error: dict[str, Any]) -> bool:
        """Fail a validating or in-progress batch (its owner's key is no longer valid).

        Its queued items fail as ``batch_failed`` and count as failed; items
        already running finish normally.

        Returns:
            True when the batch was failed, False when absent or in another
            status (a cancel in progress wins, and so does sealing).
        """
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT status, phase FROM batch_jobs WHERE id = $1 FOR NO KEY UPDATE", batch_id
            )
            if row is None or row["status"] not in ("validating", "in_progress"):
                return False
            if row["phase"] not in (PHASE_RUNNABLE, PHASE_VALIDATING):
                return False
            await conn.execute(
                "UPDATE batch_jobs SET status = 'failed', failed_at = now(), error = $2::jsonb "
                "WHERE id = $1",
                batch_id,
                _dump_json(error),
            )
            await self._settle(conn, batch_id, "failed")
        return True

    async def pause_user_batches(
        self,
        user_id: str,
        until: datetime,
        reason: str | None = None,
        *,
        key_hash: str | None = None,
    ) -> int:
        """Hold a user's validating and in-progress batches back from claims until *until*.

        ``reason`` (``quota``, ``monthly_quota``, ``role``, ``key_budget``,
        ``project_budget`` or :data:`PAUSE_ORGANIZATION_SUSPENDED`) is what the
        console shows. With ``key_hash``, only the batches created with that
        API key.

        Returns:
            The number of batches paused.
        """
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE batch_jobs SET paused_until = $2, paused_reason = $3
                WHERE id IN (
                    SELECT id FROM batch_jobs
                    WHERE user_id = $1 AND status IN ('validating', 'in_progress')
                      AND ($4::text IS NULL OR key_hash = $4)
                    ORDER BY id
                    FOR NO KEY UPDATE
                )
                """,
                user_id,
                until,
                reason,
                key_hash,
            )
        return _rowcount(result)

    async def clear_user_batch_pauses(self, user_ids: Sequence[str], reason: str) -> int:
        """Lift the pause of every batch of *user_ids* that is paused for *reason*.

        For a pause whose cause was removed, so that the batches do not wait
        for it to run out: a restore of the organization of these accounts. A
        batch paused for another reason stays paused.

        Returns:
            The number of batches that continue.
        """
        if not user_ids:
            return 0
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                """
                UPDATE batch_jobs SET paused_until = NULL, paused_reason = NULL
                WHERE id IN (
                    SELECT id FROM batch_jobs
                    WHERE user_id = ANY($1::text[]) AND paused_reason = $2
                      AND paused_until IS NOT NULL
                    ORDER BY id
                    FOR NO KEY UPDATE
                )
                """,
                list(user_ids),
                reason,
            )
        return _rowcount(result)

    async def sweep(self, *, retention_days: int) -> dict[str, int]:
        """Expire, finalize, purge and tidy up; safe to run from several processes at once.

        1. A validating or in-progress batch past ``expires_at`` becomes
           ``expired``; its queued items expire as ``batch_expired`` and count
           as failed. Items already running finish normally. A batch already
           sealing is not touched: its result is fixed. A batch with no window
           (null ``expires_at``) is never expired here.
        2. An active batch with no open item left is finalized, and a batch no
           longer claimable from passes its verdict on to running items whose
           lease ran out.
        3. A finished batch past its retention, or one whose deletion waited
           for a download, is deleted with its items (at most ``_PURGE_LIMIT``
           per sweep).
        4. Expired idempotency records, read leases and old interactive-load
           rows are removed; the idempotency records of finished batches get
           their expiry.

        A batch that a step fails on is logged and left as it was, and the step
        goes on with its next batch; a step that fails as a whole is logged and
        the next step runs. So one batch that cannot be expired, finalized or
        purged holds up neither the other batches nor the tidying.

        Returns:
            ``{"expired": n, "finalized": n, "purged": n}`` (batches).
        """
        counts = {"expired": 0, "finalized": 0, "purged": 0}
        async with self._pool.acquire() as conn:
            with _sweep_step("expiring overdue batches"):
                overdue = await conn.fetch(
                    "SELECT j.id FROM batch_jobs AS j "
                    "WHERE j.status IN ('validating', 'in_progress') "
                    "AND j.phase IN ('validating', 'runnable') "
                    f"AND j.expires_at <= now() AND {_supported_kinds_sql('j')} ORDER BY j.id"
                )
                for row in overdue:
                    with _sweep_batch(row["id"], "expiry", "batch_expire_failed"):
                        async with conn.transaction():
                            status = await conn.fetchval(
                                "SELECT status FROM batch_jobs WHERE id = $1 "
                                "AND status IN ('validating', 'in_progress') "
                                "AND phase IN ('validating', 'runnable') AND expires_at <= now() "
                                "FOR NO KEY UPDATE",
                                row["id"],
                            )
                            if status is None:
                                continue
                            await conn.execute(
                                "UPDATE batch_jobs SET status = 'expired', expired_at = now() "
                                "WHERE id = $1",
                                row["id"],
                            )
                            await self._settle(conn, row["id"], "expired")
                            counts["expired"] += 1

            with _sweep_step("finalizing batches"):
                for row in await conn.fetch(_SWEEP_SETTLE_CANDIDATES_SQL):
                    with _sweep_batch(row["id"], "finalization", "batch_finalize_failed"):
                        async with conn.transaction():
                            status = await conn.fetchval(
                                "SELECT status FROM batch_jobs WHERE id = $1 FOR NO KEY UPDATE",
                                row["id"],
                            )
                            if status is not None and await self._settle(conn, row["id"], status):
                                counts["finalized"] += 1

            with _sweep_step("purging batches"):
                counts["purged"] = await self._purge_retained(conn, int(retention_days))

            with _sweep_step("removing expired records"):
                # Records whose batch ended get the expiry its end gives them;
                # records whose batch vanished without one (a purge by an older
                # version) expire now.
                await conn.execute(
                    f"""
                    UPDATE batch_idempotency AS r
                    SET expires_at = {_ENDED_AT} + make_interval(secs => $1)
                    FROM batch_jobs AS j
                    WHERE r.batch_id = j.id AND r.expires_at IS NULL
                      AND j.status IN ('completed', 'failed', 'expired', 'cancelled')
                      AND j.phase IN ('runnable', 'sealed')
                    """,
                    float(IDEMPOTENCY_RETENTION_SECONDS),
                )
                await conn.execute(
                    "UPDATE batch_idempotency AS r SET expires_at = now() "
                    "WHERE r.expires_at IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM batch_jobs AS j WHERE j.id = r.batch_id)"
                )
                await conn.execute(
                    "DELETE FROM batch_idempotency WHERE expires_at IS NOT NULL AND expires_at <= now()"
                )
                await conn.execute("DELETE FROM batch_read_leases WHERE expires_at <= now()")
                await conn.execute(
                    "DELETE FROM batch_interactive_load WHERE updated_at < now() - interval '10 minutes'"
                )
        return counts

    @classmethod
    async def _purge_retained(cls, conn: Any, retention_days: int) -> int:
        """Purge up to ``_PURGE_LIMIT`` batches, oldest first, one at a time; return how many.

        One statement finds the oldest purgeable batches, up to the sweep's
        budget, and each is then purged on its own (:meth:`_purge_batch`): a
        batch can hold tens of thousands of items, and the next sweep
        continues. Finding them reads every finished batch, so it is done once,
        not once per batch.

        A batch another sweep is purging, or no longer purgeable, is skipped. If
        that left the budget unspent while there may be more, the search goes on
        past the batches tried, as a statement per batch skipping locked rows
        did; it never reads the table more often than that did. A batch whose
        purge fails is logged and skipped too: the oldest comes first in every
        sweep, so it would otherwise stop every purge after it.
        """
        purged = 0
        tried: list[str] = []
        for _ in range(_PURGE_LIMIT):
            wanted = _PURGE_LIMIT - purged
            candidates = await conn.fetch(_PURGE_CANDIDATES_SQL, retention_days, wanted, tried)
            for row in candidates:
                tried.append(row["id"])
                with _sweep_batch(row["id"], "purge", "batch_purge_failed"):
                    if await cls._purge_batch(conn, retention_days, row["id"]):
                        purged += 1
            if len(candidates) < wanted or purged >= _PURGE_LIMIT:
                break
        return purged

    @classmethod
    async def _purge_batch(cls, conn: Any, retention_days: int, batch_id: str) -> bool:
        """Purge one batch if it may be purged now: its items a slice at a time, then itself.

        As in an erasure (:meth:`_erase_batch`), each slice is a transaction of
        its own, so what a purge cut short deleted stays deleted; the first
        marks the batch deleted (:data:`_PURGE_MARK_SQL`), so it stays
        purgeable and no download starts on what is left. The batch row goes
        with the last slice (:data:`_PURGE_ONE_SQL`).

        Returns:
            True when the batch was deleted.
        """
        while True:
            async with conn.transaction():
                if await conn.fetchval(_PURGE_MARK_SQL, retention_days, batch_id) is None:
                    return False
                if await cls._delete_item_slice(conn, batch_id):
                    continue
                return await conn.fetchval(_PURGE_ONE_SQL, retention_days, batch_id) is not None

    # -- validation and sealing (work leases on the batch row) ------------------

    async def claim_batch_work(
        self, *, phase: str, worker_id: str, lease_seconds: int, limit: int = 1
    ) -> list[dict[str, Any]]:
        """Take the work lease of batches waiting in *phase* (``validating`` or ``sealing``).

        A batch whose previous holder's lease ran out is taken over. Sealing
        bumps ``seal_generation``, so only the newest holder can publish.

        Returns:
            The batch rows taken, with ``seal_generation`` as now leased.
        """
        if phase not in (PHASE_VALIDATING, PHASE_SEALING):
            raise ValueError(f"no work in phase {phase!r}")
        status_filter = "AND j.status = 'validating'" if phase == PHASE_VALIDATING else ""
        async with self._pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                f"""
                UPDATE batch_jobs AS j
                SET work_owner = $2,
                    work_expires_at = now() + make_interval(secs => $3),
                    seal_generation = j.seal_generation + CASE WHEN $1 = 'sealing' THEN 1 ELSE 0 END
                WHERE j.id IN (
                    SELECT j.id FROM batch_jobs AS j
                    WHERE j.phase = $1 {status_filter}
                      AND j.delete_requested_at IS NULL
                      AND (j.work_expires_at IS NULL OR j.work_expires_at <= now())
                      AND {_supported_kinds_sql("j")}
                    ORDER BY j.created_at, j.id
                    LIMIT $4
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING {", ".join(f"j.{c.strip()}" for c in _BATCH_COLUMNS.split(","))},
                          j.seal_generation, j.retention_seconds
                """,
                phase,
                worker_id,
                float(lease_seconds),
                limit,
            )
        result = []
        for row in rows:
            batch = _batch_row(row)
            batch["seal_generation"] = row["seal_generation"]
            batch["retention_seconds"] = row["retention_seconds"]
            result.append(batch)
        return result

    async def extend_batch_work(
        self, *, batch_id: str, worker_id: str, lease_seconds: int, phase: str
    ) -> bool:
        """Extend a work lease; False when it is no longer this worker's (or the phase moved on)."""
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE batch_jobs SET work_expires_at = now() + make_interval(secs => $3) "
                "WHERE id = $1 AND work_owner = $2 AND phase = $4 "
                "AND delete_requested_at IS NULL",
                batch_id,
                worker_id,
                float(lease_seconds),
                phase,
            )
        return _rowcount(result) > 0

    async def validation_status(self, batch_id: str, worker_id: str) -> str | None:
        """The status of a batch this worker validates, or None once it lost the lease."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT status FROM batch_jobs WHERE id = $1 AND work_owner = $2 "
                "AND phase = 'validating' AND delete_requested_at IS NULL",
                batch_id,
                worker_id,
            )

    async def reset_staged_items(self, batch_id: str, worker_id: str) -> bool:
        """Remove what an earlier validation of a batch staged, before starting over."""
        async with self._pool.acquire() as conn, conn.transaction():
            owned = await conn.fetchval(
                "SELECT TRUE FROM batch_jobs WHERE id = $1 AND work_owner = $2 "
                "AND phase = 'validating' FOR NO KEY UPDATE",
                batch_id,
                worker_id,
            )
            if not owned:
                return False
            await conn.execute("DELETE FROM batch_items WHERE batch_id = $1", batch_id)
            await conn.execute(
                "UPDATE batch_jobs SET request_count = 0, model_ids = '[]'::jsonb WHERE id = $1",
                batch_id,
            )
        return True

    async def stage_items(
        self,
        *,
        batch_id: str,
        worker_id: str,
        user_id: str,
        items: list[dict[str, Any]],
        max_queued: int | None,
    ) -> bool:
        """Add a chunk of validated items to a batch still being validated.

        Under the user's admission lock the chunk is checked against the
        user's queued-request cap and reserved by raising the batch's
        ``request_count``. Nothing here is claimable: the batch stays in phase
        ``validating`` until :meth:`publish_validated`.

        Returns:
            False when the batch is no longer this worker's to validate (or no
            longer ``validating``): nothing was staged.

        Raises:
            BatchItemUnstorable: An item's request is nested too deeply to
                store; nothing was staged.
            BatchLimitExceeded: The user's queued-request cap would be exceeded.
        """
        records = [
            (batch_id, item["custom_id"], item["model_id"], request, item.get("line_no"))
            for item, request in zip(items, await _dump_requests(items), strict=True)
        ]
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(_CLAIM_LOCK_SQL, _USER_ADMISSION_LOCK_CLASS, user_id)
            owned = await conn.fetchval(
                "SELECT TRUE FROM batch_jobs WHERE id = $1 AND work_owner = $2 "
                "AND phase = 'validating' AND status = 'validating' "
                "AND delete_requested_at IS NULL FOR NO KEY UPDATE",
                batch_id,
                worker_id,
            )
            if not owned:
                return False
            await self._check_user_caps(
                conn, user_id, max_active=None, max_queued=max_queued, requested=len(records)
            )
            if records:
                await conn.copy_records_to_table(
                    "batch_items", records=records, columns=_ITEM_COPY_COLUMNS
                )
            await conn.execute(
                "UPDATE batch_jobs SET request_count = request_count + $2, "
                "work_expires_at = GREATEST(work_expires_at, now() + interval '60 seconds') "
                "WHERE id = $1",
                batch_id,
                len(records),
            )
        return True

    async def publish_validated(
        self, *, batch_id: str, worker_id: str, model_ids: list[str]
    ) -> dict[str, Any] | None:
        """Make a validated batch runnable: flip the phase, nothing else.

        Returns:
            The batch row, or None when the batch is no longer this worker's
            to validate or was cancelled, expired or failed meanwhile.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                f"""
                UPDATE batch_jobs
                SET phase = 'runnable', status = 'in_progress', in_progress_at = now(),
                    model_ids = $3::jsonb, work_owner = NULL, work_expires_at = NULL
                WHERE id = $1 AND work_owner = $2 AND phase = 'validating'
                  AND status = 'validating' AND delete_requested_at IS NULL
                RETURNING {_BATCH_COLUMNS}
                """,
                batch_id,
                worker_id,
                json.dumps(sorted(set(model_ids))),
            )
            if row is None:
                return None
            if not await conn.fetchval(_HAS_OPEN_ITEMS_SQL, batch_id):
                await self._settle(conn, batch_id, "in_progress")
                row = await conn.fetchrow(
                    f"SELECT {_BATCH_COLUMNS} FROM batch_jobs WHERE id = $1", batch_id
                )
        return _batch_row(row)

    async def fail_validation(
        self,
        *,
        batch_id: str,
        worker_id: str | None,
        errors: dict[str, Any] | None,
        error: dict[str, Any] | None = None,
    ) -> bool:
        """Fail a batch whose input did not validate: nothing of it ever runs.

        Its staged items are removed, it counts no request, and it is final
        (``failed``) with ``validation_error`` holding the problems found, or
        with ``error`` saying why the whole batch failed when the input was
        never judged (its key no longer authenticates). A batch cancelled or
        expired while it was validated ends that way instead (``errors`` and
        ``error`` are then ignored). With ``worker_id`` None, as from the
        sweep, any lease is taken over.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT status FROM batch_jobs WHERE id = $1 AND phase = 'validating' "
                "AND ($2::text IS NULL OR work_owner = $2) FOR NO KEY UPDATE",
                batch_id,
                worker_id,
            )
            if row is None:
                return False
            await conn.execute("DELETE FROM batch_items WHERE batch_id = $1", batch_id)
            final = {"validating": "failed", "cancelling": "cancelled", "expired": "expired"}.get(
                row["status"], "failed"
            )
            # The status itself moves when the batch is sealed, like every
            # other file batch; until then it shows as finalizing/cancelling.
            await conn.execute(
                """
                UPDATE batch_jobs
                SET request_count = 0, completed_count = 0, failed_count = 0,
                    cancelled_count = 0, expired_count = 0,
                    validation_error = CASE WHEN $2 = 'failed' THEN $3::jsonb END,
                    error = CASE WHEN $2 = 'failed' THEN COALESCE($4::jsonb, error)
                                 ELSE error END,
                    phase = 'runnable', work_owner = NULL, work_expires_at = NULL
                WHERE id = $1
                """,
                batch_id,
                final,
                _dump_json(errors),
                _dump_json(error),
            )
            await self._finalize(conn, batch_id, final)
        return True

    async def stale_validations(self) -> list[str]:
        """Batches in validation that were cancelled or expired and whose validator is gone."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT j.id FROM batch_jobs AS j
                WHERE j.phase = 'validating' AND j.status <> 'validating'
                  AND (j.work_expires_at IS NULL OR j.work_expires_at <= now())
                  AND {_supported_kinds_sql("j")}
                ORDER BY j.id
                """
            )
        return [row["id"] for row in rows]

    async def commit_seal(
        self,
        *,
        batch_id: str,
        worker_id: str,
        generation: int,
        files: list[dict[str, Any]],
        event: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Publish a sealed file batch: its output manifests and final status, at once.

        Applies only while the batch is still ``sealing`` under this worker's
        lease and generation; otherwise nothing changes (another worker
        sealed, or the batch was deleted). Any manifest of an older generation
        is removed in the same transaction, so exactly one set is valid.

        Args:
            files: ``{"id", "kind" ("output"|"error"), "filename", "bytes",
                "sha256", "line_count", "renderer_version"}`` per file.
            event: A webhook event ``{"id", "type", "payload"}`` to enqueue,
                for an owner with a webhook configured.

        Returns:
            The batch row now sealed, or None.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT user_id, pending_terminal_status, retention_seconds FROM batch_jobs "
                "WHERE id = $1 AND phase = 'sealing' AND work_owner = $2 "
                "AND seal_generation = $3 AND delete_requested_at IS NULL FOR NO KEY UPDATE",
                batch_id,
                worker_id,
                generation,
            )
            if row is None:
                return None
            await conn.execute(
                "DELETE FROM batch_files WHERE batch_id = $1 AND kind IN ('output', 'error')",
                batch_id,
            )
            output_id = error_id = None
            for spec in files:
                await conn.execute(
                    """
                    INSERT INTO batch_files
                        (id, user_id, purpose, kind, filename, status, bytes, sha256,
                         line_count, batch_id, generation, renderer_version, ready_at)
                    VALUES ($1, $2, 'batch_output', $3, $4, 'ready', $5, $6, $7, $8, $9, $10, now())
                    """,
                    spec["id"],
                    row["user_id"],
                    spec["kind"],
                    spec["filename"],
                    int(spec["bytes"]),
                    spec["sha256"],
                    int(spec["line_count"]),
                    batch_id,
                    generation,
                    int(spec["renderer_version"]),
                )
                if spec["kind"] == "output":
                    output_id = spec["id"]
                else:
                    error_id = spec["id"]
            final = row["pending_terminal_status"] or "completed"
            column = _STATUS_TIMESTAMP[final]
            sealed = await conn.fetchrow(
                f"""
                UPDATE batch_jobs
                SET phase = 'sealed', status = $2, sealed_at = now(),
                    {column} = COALESCE({column}, now()),
                    output_file_id = $3, error_file_id = $4,
                    results_expires_at = now() + make_interval(
                        secs => COALESCE(retention_seconds, $5)::double precision),
                    work_owner = NULL, work_expires_at = NULL
                WHERE id = $1
                RETURNING {_BATCH_COLUMNS}
                """,
                batch_id,
                final,
                output_id,
                error_id,
                float(7 * 86400),
            )
            if event is not None:
                await _enqueue_event(conn, row["user_id"], batch_id, event)
        return _batch_row(sealed)

    async def seal_backlog(self) -> int:
        """How many batches are waiting to be sealed (for the error metric)."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval("SELECT count(*) FROM batch_jobs WHERE phase = 'sealing'")

    # -- shared interactive load ------------------------------------------------

    async def publish_interactive_load(self, *, process_id: str, load: dict[str, int]) -> None:
        """Replace this process's row set in the shared interactive-load view."""
        models = sorted(load)
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM batch_interactive_load WHERE process_id = $1 "
                "AND NOT (model_id = ANY($2::text[]))",
                process_id,
                models,
            )
            await conn.execute(
                """
                INSERT INTO batch_interactive_load (process_id, model_id, in_flight, updated_at)
                SELECT $1, m, n, now() FROM unnest($2::text[], $3::int[]) AS t(m, n)
                ON CONFLICT (process_id, model_id) DO UPDATE SET
                    in_flight = EXCLUDED.in_flight, updated_at = EXCLUDED.updated_at
                """,
                process_id,
                models,
                [int(load[m]) for m in models],
            )
            # A heartbeat row, so an idle process still shows it is alive.
            await conn.execute(
                """
                INSERT INTO batch_interactive_load (process_id, model_id, in_flight, updated_at)
                VALUES ($1, '', 0, now())
                ON CONFLICT (process_id, model_id) DO UPDATE SET updated_at = now()
                """,
                process_id,
            )

    async def interactive_load(
        self, *, ttl_seconds: float, exclude_process: str | None = None
    ) -> dict[str, int]:
        """Interactive requests in flight per model, from fresh rows only, in one snapshot.

        ``exclude_process`` leaves one process's rows out (the reader's own,
        which it replaces with its live count).
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT model_id, sum(in_flight)::int AS in_flight
                FROM batch_interactive_load
                WHERE updated_at > now() - make_interval(secs => $1) AND model_id <> ''
                  AND ($2::text IS NULL OR process_id <> $2)
                GROUP BY model_id
                """,
                float(ttl_seconds),
                exclude_process,
            )
        return {row["model_id"]: row["in_flight"] for row in rows}

    async def withdraw_interactive_load(self, process_id: str) -> None:
        """Remove this process's rows (a clean stop)."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM batch_interactive_load WHERE process_id = $1", process_id
            )

    # -- read leases ---------------------------------------------------------------

    async def take_read_lease(
        self, *, batch_id: str | None = None, file_id: str | None = None, ttl_seconds: int
    ) -> str:
        """Register a download in progress; deletion of what it reads waits for it.

        The lease is stamped on the resource row itself (``read_lease_until``)
        in the same transaction as the lease record. Taking it updates that
        row, so it waits for a deletion holding the row and then finds it gone,
        and a deletion that chose the row from an older snapshot sees the
        newer lease when it locks the row, and skips it.

        Raises:
            LookupError: The batch (or file) is gone or being deleted.
        """
        lease_id = secrets.token_hex(12)
        async with self._pool.acquire() as conn, conn.transaction():
            if batch_id is not None:
                found = await conn.fetchval(
                    "UPDATE batch_jobs SET read_lease_until = GREATEST("
                    "COALESCE(read_lease_until, now()), now() + make_interval(secs => $2)) "
                    "WHERE id = $1 AND delete_requested_at IS NULL RETURNING id",
                    batch_id,
                    float(ttl_seconds),
                )
            else:
                found = await conn.fetchval(
                    "UPDATE batch_files SET read_lease_until = GREATEST("
                    "COALESCE(read_lease_until, now()), now() + make_interval(secs => $2)) "
                    "WHERE id = $1 RETURNING id",
                    file_id,
                    float(ttl_seconds),
                )
            if found is None:
                raise LookupError(batch_id or file_id)
            await conn.execute(
                "INSERT INTO batch_read_leases (lease_id, batch_id, file_id, expires_at) "
                "VALUES ($1, $2, $3, now() + make_interval(secs => $4))",
                lease_id,
                batch_id,
                file_id,
                float(ttl_seconds),
            )
        return lease_id

    async def renew_read_lease(self, lease_id: str, *, ttl_seconds: int) -> bool:
        """Keep a download's lease alive; False when it is gone (or its resource is)."""
        async with self._pool.acquire() as conn, conn.transaction():
            lease = await conn.fetchrow(
                "UPDATE batch_read_leases SET expires_at = now() + make_interval(secs => $2) "
                "WHERE lease_id = $1 RETURNING batch_id, file_id",
                lease_id,
                float(ttl_seconds),
            )
            if lease is None:
                return False
            if lease["batch_id"] is not None:
                found = await conn.fetchval(
                    "UPDATE batch_jobs SET read_lease_until = GREATEST("
                    "COALESCE(read_lease_until, now()), now() + make_interval(secs => $2)) "
                    "WHERE id = $1 RETURNING id",
                    lease["batch_id"],
                    float(ttl_seconds),
                )
            else:
                found = await conn.fetchval(
                    "UPDATE batch_files SET read_lease_until = GREATEST("
                    "COALESCE(read_lease_until, now()), now() + make_interval(secs => $2)) "
                    "WHERE id = $1 RETURNING id",
                    lease["file_id"],
                    float(ttl_seconds),
                )
            return found is not None

    async def drop_read_lease(self, lease_id: str) -> None:
        """End a download's lease (the row's horizon simply lapses)."""
        async with self._pool.acquire() as conn:
            await conn.execute("DELETE FROM batch_read_leases WHERE lease_id = $1", lease_id)

    async def batch_exists(self, batch_id: str) -> bool:
        """Whether the batch's rows are still stored (deleted-but-read ones included)."""
        async with self._pool.acquire() as conn:
            return bool(await conn.fetchval("SELECT TRUE FROM batch_jobs WHERE id = $1", batch_id))

    async def batch_intact(self, batch_id: str) -> bool:
        """Whether a download that has read the batch to its end read all of it.

        False once the batch is gone, and from the moment its owner's erasure
        begins: :meth:`delete_user_batches` removes a batch's items a slice at
        a time and its row with the last slice, so until then the row is there
        while pages a download has yet to read may already be gone. The account
        is marked ``hard_delete_pending`` before the first slice and stays
        marked until the erasure is done. A deletion the owner asked for keeps
        the rows while a download reads them, so it does not count.
        """
        async with self._pool.acquire() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT TRUE FROM batch_jobs j LEFT JOIN users u ON u.id = j.user_id "
                    "WHERE j.id = $1 AND u.hard_delete_pending IS NOT TRUE",
                    batch_id,
                )
            )

    # -- admin: per-model caps ---------------------------------------------------

    async def list_model_limits(self) -> dict[str, int]:
        """Return every per-model cap override: model id to its maximum concurrency."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("SELECT model_id, max_concurrency FROM batch_model_limits")
        return {row["model_id"]: row["max_concurrency"] for row in rows}

    async def set_model_limit(
        self, model_id: str, max_concurrency: int, updated_by: str | None
    ) -> None:
        """Set (insert or replace) a model's cap; 0 pauses batch work on it.

        Raises:
            ValueError: *max_concurrency* is negative.
        """
        if max_concurrency < 0:
            raise ValueError("max_concurrency must be >= 0")
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO batch_model_limits (model_id, max_concurrency, updated_by, updated_at)
                VALUES ($1, $2, $3, now())
                ON CONFLICT (model_id) DO UPDATE SET
                    max_concurrency = EXCLUDED.max_concurrency,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = EXCLUDED.updated_at
                """,
                model_id,
                int(max_concurrency),
                updated_by,
            )

    async def delete_model_limit(self, model_id: str) -> bool:
        """Remove a model's override, so the default cap applies. True when one existed."""
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM batch_model_limits WHERE model_id = $1", model_id
            )
        return _rowcount(result) > 0

    async def model_stats(self) -> dict[str, dict[str, int]]:
        """Count open items per model.

        Returns:
            ``{model_id: {"running": n, "queued": n}}`` for every model with an
            open item; ``running`` counts live leases only.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT model_id,
                       count(*) FILTER (
                           WHERE status = 'running' AND lease_expires_at > now()
                       ) AS running,
                       count(*) FILTER (WHERE status = 'queued') AS queued
                FROM batch_items
                WHERE status IN ('queued', 'running')
                GROUP BY model_id
                """
            )
        return {
            row["model_id"]: {"running": row["running"], "queued": row["queued"]} for row in rows
        }

    async def batch_activity(self, batch_ids: list[str]) -> dict[str, dict[str, Any]]:
        """How the open requests of each of *batch_ids* stand now, for the admin console.

        Meant for the open batches of one page: it reads every open item of
        each (through ``idx_batch_items_open``), so ask only about open ones.

        Returns:
            ``{batch_id: counts}`` for every id asked about: ``running`` (live
            leases), ``stalled`` (running, lease run out: the next claim takes
            it back), ``queued`` (waiting, the deferred ones included; for a
            batch still in phase ``validating``, the items staged so far,
            which nothing claims until it is published), ``deferred`` (queued
            but not due yet: handed back with a delay after a retryable error,
            a capacity wait, an owner's slot, spend or account check, or lab
            routes switched off for batch work), ``next_attempt_at`` (when
            the first deferred one is due; None without one) and ``models``
            (``{model_id: {"queued": n, "deferred": n}}`` for each model the
            batch has an open item of, so the console can tell which of a
            batch's models it waits on). A batch with no open item has zeros
            and no model.
        """
        ids = list(dict.fromkeys(batch_ids))
        if not ids:
            return {}
        async with self._pool.acquire() as conn:
            # By batch and model in one read (the index's leading columns);
            # the batch totals are summed below.
            rows = await conn.fetch(
                """
                SELECT batch_id,
                       model_id,
                       count(*) FILTER (
                           WHERE status = 'running' AND lease_expires_at > now()
                       ) AS running,
                       count(*) FILTER (
                           WHERE status = 'running' AND lease_expires_at <= now()
                       ) AS stalled,
                       count(*) FILTER (WHERE status = 'queued') AS queued,
                       count(*) FILTER (
                           WHERE status = 'queued' AND next_attempt_at > now()
                       ) AS deferred,
                       min(next_attempt_at) FILTER (
                           WHERE status = 'queued' AND next_attempt_at > now()
                       ) AS next_attempt_at
                FROM batch_items
                WHERE batch_id = ANY($1::text[]) AND status IN ('queued', 'running')
                GROUP BY batch_id, model_id
                ORDER BY batch_id, model_id
                """,
                ids,
            )
        activity: dict[str, dict[str, Any]] = {
            batch_id: {
                "running": 0,
                "stalled": 0,
                "queued": 0,
                "deferred": 0,
                "next_attempt_at": None,
                "models": {},
            }
            for batch_id in ids
        }
        for row in rows:
            counts = activity[row["batch_id"]]
            for key in ("running", "stalled", "queued", "deferred"):
                counts[key] += row[key]
            due = row["next_attempt_at"]
            if due is not None and (
                counts["next_attempt_at"] is None or due < counts["next_attempt_at"]
            ):
                counts["next_attempt_at"] = due
            counts["models"][row["model_id"]] = {
                "queued": row["queued"],
                "deferred": row["deferred"],
            }
        return activity

    async def health(
        self, *, recent_seconds: float, seen_seconds: float, load_ttl_seconds: float
    ) -> dict[str, Any]:
        """What batch work is doing across the deployment, for the admin console.

        Read from the database, so every process's work is in it; the
        process-local state (a model a worker cools down, say) is the
        scheduler's own (``BatchScheduler.status_snapshot``).

        Returns:
            ``models``: one row per model with an open item: ``running`` (live
            leases), ``stalled`` (running, lease run out: its worker stopped
            without handing it back, and another takes it over), ``ready``
            (queued, due, in a batch items may be claimed from: waiting only
            for capacity), ``backing_off`` (queued, waiting out a retry
            backoff or a capacity wait), ``paused`` (queued in a batch paused
            for its owner's quota, budget or role), ``held`` (queued in a batch
            nothing may be claimed from for another reason: still being
            prepared, cancelling, being deleted, its window just closed),
            ``retrying`` (queued after a failed attempt), ``ready_owners``
            (the owners of the ready items: each runs only their role's batch
            quota at a time per worker), ``oldest_ready_at`` (when the
            longest-waiting ready item was created) and ``next_retry_at``.

            ``interactive``: the interactive requests in flight per canonical
            model id, as every process last published them within
            ``load_ttl_seconds`` (the age past which the workers stop counting
            a process's rows): what batch work on the model yields to.

            ``workers``: one row per worker that holds a running item or
            published its heartbeat within ``seen_seconds``: ``running``,
            ``stalled``, ``lease_expires_at`` (its earliest lease) and
            ``seen_at`` (its last heartbeat; None for a worker that never
            published one, or not lately).

            ``paused``: one row per pause reason: ``batches``, ``users``,
            ``until`` (the latest).

            ``recent``: the attempts of unfinished batches that ended within
            ``recent_seconds``, one row per ``outcome`` and error ``code``,
            with ``attempts``. Only unfinished batches, so the read stays on
            the attempts index; a finished batch's outcome is in its counts.
        """
        async with self._pool.acquire() as conn:
            models = await conn.fetch(
                f"""
                SELECT i.model_id,
                       count(*) FILTER (
                           WHERE i.status = 'running' AND i.lease_expires_at > now()
                       ) AS running,
                       count(*) FILTER (
                           WHERE i.status = 'running' AND i.lease_expires_at <= now()
                       ) AS stalled,
                       count(*) FILTER (
                           WHERE i.status = 'queued' AND {_claimable_job_sql("j")}
                             AND (i.next_attempt_at IS NULL OR i.next_attempt_at <= now())
                       ) AS ready,
                       count(*) FILTER (
                           WHERE i.status = 'queued' AND {_claimable_job_sql("j")}
                             AND i.next_attempt_at > now()
                       ) AS backing_off,
                       count(*) FILTER (
                           WHERE i.status = 'queued' AND {_PAUSED_JOB_SQL}
                       ) AS paused,
                       count(*) FILTER (
                           WHERE i.status = 'queued' AND NOT {_claimable_job_sql("j")}
                             AND NOT COALESCE({_PAUSED_JOB_SQL}, false)
                       ) AS held,
                       count(*) FILTER (
                           WHERE i.status = 'queued' AND i.attempts > 0
                       ) AS retrying,
                       count(DISTINCT j.user_id) FILTER (
                           WHERE i.status = 'queued' AND {_claimable_job_sql("j")}
                             AND (i.next_attempt_at IS NULL OR i.next_attempt_at <= now())
                       ) AS ready_owners,
                       min(i.created_at) FILTER (
                           WHERE i.status = 'queued' AND {_claimable_job_sql("j")}
                             AND (i.next_attempt_at IS NULL OR i.next_attempt_at <= now())
                       ) AS oldest_ready_at,
                       min(i.next_attempt_at) FILTER (
                           WHERE i.status = 'queued' AND i.next_attempt_at > now()
                       ) AS next_retry_at
                FROM batch_items AS i
                JOIN batch_jobs AS j ON j.id = i.batch_id
                WHERE i.status IN ('queued', 'running')
                GROUP BY i.model_id
                ORDER BY i.model_id
                """
            )
            interactive = await conn.fetch(
                """
                SELECT model_id, sum(in_flight)::int AS in_flight
                FROM batch_interactive_load
                WHERE updated_at > now() - make_interval(secs => $1) AND model_id <> ''
                GROUP BY model_id
                """,
                float(load_ttl_seconds),
            )
            workers = await conn.fetch(
                """
                WITH holders AS (
                    SELECT claimed_by AS worker_id,
                           count(*) FILTER (WHERE lease_expires_at > now()) AS running,
                           count(*) FILTER (WHERE lease_expires_at <= now()) AS stalled,
                           min(lease_expires_at) AS lease_expires_at
                    FROM batch_items
                    WHERE status = 'running' AND claimed_by IS NOT NULL
                    GROUP BY claimed_by
                ),
                seen AS (
                    SELECT process_id AS worker_id, max(updated_at) AS seen_at
                    FROM batch_interactive_load
                    WHERE updated_at > now() - make_interval(secs => $1)
                    GROUP BY process_id
                )
                SELECT COALESCE(h.worker_id, s.worker_id) AS worker_id,
                       COALESCE(h.running, 0) AS running,
                       COALESCE(h.stalled, 0) AS stalled,
                       h.lease_expires_at,
                       s.seen_at
                FROM holders AS h
                FULL JOIN seen AS s ON s.worker_id = h.worker_id
                ORDER BY 1
                """,
                float(seen_seconds),
            )
            paused = await conn.fetch(
                f"""
                SELECT COALESCE(j.paused_reason, 'other') AS reason,
                       count(*) AS batches,
                       count(DISTINCT j.user_id) AS users,
                       max(j.paused_until) AS until
                FROM batch_jobs AS j
                WHERE {_PAUSED_JOB_SQL}
                GROUP BY 1
                ORDER BY 1
                """
            )
            recent = await conn.fetch(
                """
                SELECT a.outcome, a.error->>'code' AS code, count(*) AS attempts
                FROM batch_jobs AS j
                JOIN batch_attempts AS a ON a.batch_id = j.id
                WHERE j.status IN ('validating', 'in_progress', 'finalizing', 'cancelling')
                  AND a.finished_at > now() - make_interval(secs => $1)
                GROUP BY 1, 2
                ORDER BY 3 DESC, 1, 2
                """,
                float(recent_seconds),
            )
        return {
            "models": [dict(row) for row in models],
            "interactive": {row["model_id"]: row["in_flight"] for row in interactive},
            "workers": [dict(row) for row in workers],
            "paused": [dict(row) for row in paused],
            "recent": [dict(row) for row in recent],
        }

    async def item_diagnostics(
        self,
        batch_id: str,
        *,
        status: str | None = None,
        after: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], bool]:
        """A page of a batch's items as the worker sees them, without their content.

        No request or response: what the item is doing, which needs no
        ``db_store_full_content``. In submission order, optionally of one
        ``status``: ``id, custom_id, model_id, status, attempts,
        next_attempt_at, claimed_by, lease_expires_at, started_at,
        completed_at, status_code, error`` (``{code, message, status}`` of the
        last attempt, the message cut at 500 characters), ``prompt_tokens,
        completion_tokens, cost_usd, cost_status, request_id``.

        Returns:
            ``(rows, more)``.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, custom_id, model_id, status, attempts, next_attempt_at,
                       claimed_by, lease_expires_at, started_at, completed_at, status_code,
                       error->>'code' AS error_code,
                       left(error->>'message', 500) AS error_message,
                       error->'status' AS error_status,
                       prompt_tokens, completion_tokens, cost_usd, cost_status, request_id
                FROM batch_items
                WHERE batch_id = $1 AND id > $2 AND ($3::text IS NULL OR status = $3)
                ORDER BY id
                LIMIT $4
                """,
                batch_id,
                after,
                status,
                limit + 1,
            )
        page = []
        for row in rows[:limit]:
            item = dict(row)
            code = item.pop("error_code")
            message = item.pop("error_message")
            error_status = _load_json(item.pop("error_status"))
            item["error"] = (
                None
                if code is None and message is None
                else {
                    "code": code,
                    "message": message,
                    "status": error_status if isinstance(error_status, int) else None,
                }
            )
            item["cost_usd"] = float(item["cost_usd"]) if item["cost_usd"] is not None else None
            page.append(item)
        return page, len(rows) > limit

    async def item_breakdown(self, batch_id: str) -> dict[str, list[dict[str, Any]]]:
        """How a batch's items stand and how its attempts went, counted by error code.

        Returns:
            ``items``: one row per item ``status`` and the ``code`` of its last
            error (None without one), with ``items`` and their ``attempts``.
            ``attempts``: one row per attempt ``outcome`` (``succeeded``,
            ``failed``, ``retry``, ``released``, ``abandoned``; None while
            running) and error ``code``, with ``attempts``: the retries an item
            went through even when it succeeded in the end.
        """
        async with self._pool.acquire() as conn:
            items = await conn.fetch(
                """
                SELECT status, error->>'code' AS code, count(*) AS items,
                       sum(attempts)::bigint AS attempts
                FROM batch_items
                WHERE batch_id = $1
                GROUP BY 1, 2
                ORDER BY 3 DESC, 1, 2
                """,
                batch_id,
            )
            attempts = await conn.fetch(
                """
                SELECT outcome, error->>'code' AS code, count(*) AS attempts
                FROM batch_attempts
                WHERE batch_id = $1
                GROUP BY 1, 2
                ORDER BY 3 DESC, 1, 2
                """,
                batch_id,
            )
        return {
            "items": [dict(row) for row in items],
            "attempts": [dict(row) for row in attempts],
        }

    # -- internals ---------------------------------------------------------------

    async def _guarded_item_write(
        self,
        conn: Any,
        sql: str,
        item_id: int,
        worker_id: str,
        attempt: int,
        *args: Any,
    ) -> tuple[str, str, str] | None:
        """Lock an item's batch, then run a worker write carrying ``_ITEM_GUARD``.

        Returns:
            ``(batch_id, batch status, owner)`` when the write applied, None
            when the item or its batch is gone or the guard did not match.
        """
        batch = await conn.fetchrow(_LOCK_ITEM_BATCH_SQL, item_id)
        if batch is None:
            return None
        result = await conn.execute(sql, item_id, worker_id, attempt, *args)
        if _rowcount(result) == 0:
            return None
        return batch["id"], batch["status"], batch["user_id"]

    async def _settle(self, conn: Any, batch_id: str, status: str) -> str | None:
        """Bring a batch's open items in line with its *status*; finalize it when none is left.

        Must run inside the caller's transaction, holding the batch row's lock.
        A batch still validating is never touched here: its items are staged,
        not open, and its validator decides.

        Returns:
            The final status the batch moved to, or None when it did not move.
        """
        phase_row = await conn.fetchrow(
            "SELECT phase, schema_version FROM batch_jobs WHERE id = $1", batch_id
        )
        if phase_row is None or phase_row["phase"] != PHASE_RUNNABLE:
            return None
        verdict = _ITEM_VERDICTS.get(status)
        if verdict is not None:
            stale = await conn.fetch(_EXPIRED_RUNNING_SQL, batch_id)
            if stale:
                await self._abandon_attempts(
                    conn, [(row["id"], row["attempt_seq"]) for row in stale]
                )
            item_status, error = verdict
            settled = _rowcount(
                await conn.execute(_SETTLE_ITEMS_SQL, batch_id, item_status, _dump_json(error))
            )
            if settled:
                if status == "cancelling":
                    await conn.execute(
                        "UPDATE batch_jobs SET cancelled_count = cancelled_count + $2 WHERE id = $1",
                        batch_id,
                        settled,
                    )
                else:
                    await conn.execute(
                        "UPDATE batch_jobs SET failed_count = failed_count + $2, "
                        "expired_count = expired_count + $3 WHERE id = $1",
                        batch_id,
                        settled,
                        settled if status == "expired" else 0,
                    )
        final = _FINAL_STATUS.get(status)
        if final is None or await conn.fetchval(_HAS_OPEN_ITEMS_SQL, batch_id):
            return None
        if status in ("failed", "expired") and phase_row["schema_version"] < 2:
            # A batch stored before phases existed is already final in these
            # statuses; there is nothing to seal.
            return None
        await self._finalize(conn, batch_id, final)
        return final

    async def _finalize(self, conn: Any, batch_id: str, final: str) -> None:
        """Fix a batch's final status: seal it now, or hand it to a sealer (file batches)."""
        row = await conn.fetchrow(
            "SELECT user_id, api_surface, status, phase, retention_seconds, request_count, "
            "completed_count, failed_count, cancelled_count, expired_count, "
            "created_at, expires_at FROM batch_jobs WHERE id = $1",
            batch_id,
        )
        if row is None or row["phase"] in (PHASE_SEALING, PHASE_SEALED):
            return
        if row["api_surface"] == SURFACE_OPENAI_FILE:
            await conn.execute(
                "UPDATE batch_jobs SET phase = 'sealing', pending_terminal_status = $2, "
                "finalizing_at = now(), work_owner = NULL, work_expires_at = NULL WHERE id = $1",
                batch_id,
                final,
            )
            return
        column = _STATUS_TIMESTAMP[final]
        await conn.execute(
            f"""
            UPDATE batch_jobs
            SET status = $2, {column} = COALESCE({column}, now()),
                phase = 'sealed', sealed_at = now(), pending_terminal_status = $2,
                results_expires_at = now() + make_interval(
                    secs => COALESCE(retention_seconds, $3)::double precision)
            WHERE id = $1
            """,
            batch_id,
            final,
            float(7 * 86400),
        )
        await _enqueue_event(
            conn,
            row["user_id"],
            batch_id,
            terminal_event(batch_id, final, api_surface=row["api_surface"]),
        )


def terminal_event(
    batch_id: str, final_status: str, *, api_surface: str | None = None
) -> dict[str, Any]:
    """The webhook event a batch's end publishes. Never carries prompts or results.

    ``batch.<final status>`` for every batch created through ``/v1/batches``.
    A batch the retired Message Batches API stored (``api_surface`` is
    ``anthropic``) still ends with ``message_batch.ended``, the event its
    owner subscribed to when it was created; its id works on ``/v1/batches``.
    Events already in the outbox are delivered as they were written.
    """
    event_id = new_event_id()
    event_type = (
        "message_batch.ended" if api_surface == SURFACE_ANTHROPIC else f"batch.{final_status}"
    )
    return {
        "id": event_id,
        "type": event_type,
        "payload": {
            "id": event_id,
            "object": "event",
            "type": event_type,
            "created_at": int(time.time()),
            "data": {"id": batch_id},
        },
    }


async def _enqueue_event(conn: Any, user_id: str, batch_id: str, event: dict[str, Any]) -> None:
    """Add a webhook event to the outbox, when the user has an enabled webhook.

    The webhook row is locked (``FOR KEY SHARE``) until the caller's
    transaction commits, so a concurrent removal of the webhook waits for this
    event and then removes it too: an event is never left behind without the
    webhook it belongs to. A removal that committed first leaves no row to
    lock, and no event is written.
    """
    enabled = await conn.fetchval(
        "SELECT enabled FROM batch_webhooks WHERE user_id = $1 FOR KEY SHARE", user_id
    )
    if not enabled:
        return
    await conn.execute(
        """
        INSERT INTO batch_webhook_events (id, user_id, batch_id, event_type, payload)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        """,
        event["id"],
        user_id,
        batch_id,
        event["type"],
        json.dumps(event["payload"]),
    )


def _batch_row(row: Any) -> dict[str, Any]:
    """A ``batch_jobs`` row as the dict callers get, JSON decoded and cost a float."""
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "key_hash": row["key_hash"],
        "endpoint": row["endpoint"],
        "status": row["status"],
        "model_ids": list(_load_plain_json(row["model_ids"]) or []),
        "request_count": row["request_count"],
        "completed_count": row["completed_count"],
        "failed_count": row["failed_count"],
        "metadata": _load_json(row["metadata"]),
        "error": _load_json(row["error"]),
        "cost_usd": float(row["cost_usd"] or 0),
        "created_at": row["created_at"],
        "in_progress_at": row["in_progress_at"],
        "completed_at": row["completed_at"],
        "failed_at": row["failed_at"],
        "expired_at": row["expired_at"],
        "cancelling_at": row["cancelling_at"],
        "cancelled_at": row["cancelled_at"],
        "expires_at": row["expires_at"],
        "paused_until": row["paused_until"],
        "api_surface": row["api_surface"],
        "target": row["target"],
        "schema_version": row["schema_version"],
        "protocol_profile": row["protocol_profile"],
        "phase": row["phase"],
        "pending_terminal_status": row["pending_terminal_status"],
        "validation_error": _load_json(row["validation_error"]),
        "input_file_id": row["input_file_id"],
        "output_file_id": row["output_file_id"],
        "error_file_id": row["error_file_id"],
        "results_expires_at": row["results_expires_at"],
        "finalizing_at": row["finalizing_at"],
        "sealed_at": row["sealed_at"],
        "cancelled_count": row["cancelled_count"],
        "expired_count": row["expired_count"],
        "prompt_tokens": int(row["prompt_tokens"] or 0),
        "completion_tokens": int(row["completion_tokens"] or 0),
        # None for a batch stored before cache hits were recorded.
        "cache_read_tokens": (
            int(row["cache_read_tokens"]) if row.get("cache_read_tokens") is not None else None
        ),
        "unknown_cost_count": row["unknown_cost_count"],
        "idempotency_key": row["idempotency_key"],
        "display_name": row["display_name"],
        "description": row["description"],
        "created_via": row["created_via"],
        "console_spec": _load_json(row["console_spec"]),
        "paused_reason": row["paused_reason"],
    }


def _raw_result_row(row: Any) -> dict[str, Any]:
    """A :meth:`BatchStore.result_page` row: JSON decoded except the response, cost a float."""
    return {
        "id": row["id"],
        "custom_id": row["custom_id"],
        "status": row["status"],
        "status_code": row["status_code"],
        "response_text": row["response"],
        "error": _load_json(row["error"]),
        "prompt_tokens": row["prompt_tokens"],
        "completion_tokens": row["completion_tokens"],
        "cost_usd": float(row["cost_usd"]) if row["cost_usd"] is not None else None,
        "request_id": row["request_id"],
        "completed_at": row["completed_at"],
        "usage": _load_json(row["usage"]),
        "cost_status": row["cost_status"],
        "attempts": row["attempts"],
        "model_id": row["model_id"],
        "bytes": int(row["bytes"] or 0),
    }


def load_response(row: dict[str, Any]) -> dict[str, Any]:
    """Decode the response of a :meth:`BatchStore.result_page` row, in place; return the row.

    The row then carries ``response`` in place of ``response_text``. Decoding
    a large response takes a while, so callers decode one item at a time and
    yield to the event loop in between.
    """
    if "response_text" in row:
        row["response"] = _load_json(row.pop("response_text"))
    return row


def raw_response(row: dict[str, Any]) -> Any:
    """The response of a :meth:`BatchStore.result_page` row, for msgspec to encode.

    It goes into the encoded answer as its stored JSON text. Only a response in
    the envelope of :func:`_dump_json` is decoded. None when the row has none.
    """
    text = row["response_text"]
    if text is not None and text.startswith("{"):
        return msgspec.Raw(text)
    return _load_json(text)


def load_request(row: dict[str, Any]) -> dict[str, Any]:
    """Decode the request of a :meth:`BatchStore.request_page` row, in place; return the row."""
    if "request_text" in row:
        row["request"] = _load_json(row.pop("request_text"))
    return row


def _rowcount(result: Any) -> int:
    """The row count of an asyncpg command tag such as ``UPDATE 3``."""
    try:
        return int(result.rsplit(" ", 1)[-1])
    except (ValueError, AttributeError):
        return 0


def _load_plain_json(value: Any) -> Any:
    """Decode JSON text without treating a reserved payload envelope specially."""
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, ValueError):
        logger.warning("Failed to decode a batch JSON column", exc_info=True)
        return None


async def _check_creates_per_hour(conn: Any, user_id: str, max_per_hour: int) -> None:
    """Refuse a create past the user's hourly cap.

    It counts every batch the user created in the last hour, whatever its
    status: a finished or cancelled batch no longer counts as unfinished, but
    its requests and results stay stored until its retention ends. A deleted
    batch no longer holds them, and counts only until it is purged.

    Raises:
        BatchLimitExceeded: ``batches_per_hour``, with ``retry_after``.
    """
    row = await conn.fetchrow(_CREATED_LAST_HOUR_SQL, user_id, max_per_hour)
    if row["created"] >= max_per_hour:
        raise BatchLimitExceeded(
            "batches_per_hour",
            limit=max_per_hour,
            current=int(row["created"]),
            retry_after=float(row["wait"]),
        )


@dataclass(frozen=True, slots=True)
class EncodedResponse:
    """An item's response as :meth:`BatchStore.complete_item` stores it, encoded already.

    The batch worker encodes an answer as soon as it has it
    (:func:`encode_response`) and keeps only this text until the item's write
    commits. The decoded answer it came from is several times larger -- tens of
    megabytes for a long completion with ``top_logprobs`` -- and a burst of
    finished items waiting for the database held as many of those at once.
    """

    #: The JSON text the ``response`` column receives (:func:`_dump_json`).
    text: str


def encode_response(value: dict[str, Any]) -> EncodedResponse:
    """Encode *value*, a response, as :meth:`BatchStore.complete_item` stores one."""
    return EncodedResponse(cast("str", _dump_json(value)))


def _utf8_size(text: str) -> int:
    """The size of *text* in UTF-8, without encoding it when it is ASCII.

    :func:`_dump_json` writes ASCII (``json.dumps`` escapes every other
    character), and ``str.isascii`` reads a flag rather than the text.
    """
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def _dump_json(value: Any) -> str | None:
    """Encode a value for a JSONB column; None stays SQL NULL.

    Ordinary values retain their JSONB shape. A value containing a NUL uses a
    versioned JSON-array envelope because PostgreSQL JSONB cannot represent
    U+0000, even as an escape. An unpaired UTF-16 surrogate, which PostgreSQL
    refuses too, is replaced by U+FFFD.
    """
    if value is None:
        return None
    encoded = json.dumps(value)
    # ``json.dumps`` escapes a character beyond the BMP as a surrogate pair, so
    # text without ``\ud`` holds no surrogate. A lone one comes from text cut
    # inside a pair -- a provider's error message truncated in UTF-16 units --
    # and would make the write fail, leaving the request to run again at every
    # lease. Such a character is replaced, as a UTF-8 decoder replaces an
    # invalid sequence.
    if "\\ud" in encoded and _has_lone_surrogate(value):
        value = _without_lone_surrogates(value)
        encoded = json.dumps(value)
    # ``json.dumps`` writes a U+0000 anywhere in the value as the escape
    # ``\u0000``, so text without that escape holds none: walking the value
    # (slow, for a large result) is needed only when the text has it.
    if ("\\u0000" in encoded and _contains_nul(value)) or _is_json_envelope(value):
        payload = base64.b64encode(encoded.encode("utf-8")).decode("ascii")
        return json.dumps([_JSON_ENVELOPE_MARKER, payload])
    return encoded


#: A surrogate code point. ``json.loads`` joins an escaped pair into one
#: character, so one left in a decoded string is unpaired.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _has_lone_surrogate(value: Any) -> bool:
    """Whether a string anywhere in *value*, a key included, holds an unpaired surrogate."""
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            if _SURROGATE.search(current):
                return True
        elif isinstance(current, dict):
            stack.extend(current.keys())
            stack.extend(current.values())
        elif isinstance(current, list | tuple):
            stack.extend(current)
    return False


def _without_lone_surrogates(value: Any) -> Any:
    """A copy of *value* with every unpaired surrogate in its strings replaced by U+FFFD."""
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {
            _without_lone_surrogates(key): _without_lone_surrogates(item)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_without_lone_surrogates(item) for item in value]
    return value


def _users_in_lock_order(users_in_order: list[str], seqs: list[int]) -> tuple[list[str], list[int]]:
    """The users a claim served, by user id, each with the seq of its place in the service order.

    Their ``batch_user_state`` rows are locked in the order they are upserted.
    Claims for different models run at once and may serve the same users in
    opposite orders: in service order, each could hold one user's row while
    waiting for another's that the other holds, and PostgreSQL would fail one
    of them as a deadlock. The seqs still record the service order.
    """
    seq_of = dict(zip(users_in_order, seqs, strict=True))
    ordered = sorted(seq_of)
    return ordered, [seq_of[user] for user in ordered]


def _dump_request(item: dict[str, Any]) -> str | None:
    """Encode an item's request with :func:`_dump_json`, naming the item it fails for.

    Raises:
        BatchItemUnstorable: The request is nested too deeply to encode.
    """
    try:
        return _dump_json(item["request"])
    except RecursionError:
        raise BatchItemUnstorable(item["custom_id"], item.get("line_no")) from None


async def _dump_requests(items: list[dict[str, Any]]) -> list[str | None]:
    """Encode each item's request (:func:`_dump_request`), in order.

    A create call may carry tens of megabytes, so the event loop gets a turn
    after every :data:`_ENCODE_YIELD_CHARS` of output.

    Raises:
        BatchItemUnstorable: A request is nested too deeply to encode.
    """
    encoded: list[str | None] = []
    pending = 0
    for item in items:
        request = _dump_request(item)
        encoded.append(request)
        pending += len(request or "")
        if pending >= _ENCODE_YIELD_CHARS:
            pending = 0
            await asyncio.sleep(0)
    return encoded


def _load_json(value: Any) -> Any:
    """Decode ordinary JSONB and the lossless NUL envelope.

    Depending on its codec, asyncpg may return either JSON text or an
    already-decoded object.
    """
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            # The superseded string-envelope prefix was never a valid stored
            # payload shape, but preserve a direct legacy collision.
            if value.startswith(_JSON_ENVELOPE_MARKER):
                return value
            # Invalid JSON in a JSONB column signals data corruption (manual
            # edit / migration bug); surface it rather than silently dropping.
            logger.warning("Failed to decode a batch JSON column", exc_info=True)
            return None
    else:
        decoded = value
    if _is_json_envelope(decoded):
        return _load_json_envelope(decoded)
    return decoded


def _contains_nul(value: Any) -> bool:
    """Return whether a JSON-compatible value contains U+0000 in a key or value.

    The walk keeps its own stack rather than recursing: a client decides how
    deeply its request nests, and a recursive walk raised ``RecursionError`` at
    a few hundred levels -- well within what ``json.loads`` accepts.
    """
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            if "\x00" in current:
                return True
        elif isinstance(current, dict):
            stack.extend(current.keys())
            stack.extend(current.values())
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
    return False


def _is_json_envelope(value: Any) -> bool:
    """Return whether *value* has the exact reserved envelope shape."""
    return (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and value[0] == _JSON_ENVELOPE_MARKER
        and isinstance(value[1], str)
    )


def _load_json_envelope(value: list[Any] | tuple[Any, ...]) -> Any:
    """Decode one JSON-array envelope, preserving malformed collisions."""
    try:
        raw = base64.b64decode(value[1], validate=True).decode("utf-8")
        return json.loads(raw)
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        # This is not an envelope produced by _dump_json. Treat it as an
        # ordinary array so a reserved-shape collision remains lossless.
        return value


__all__ = [
    "ACTIVE_BATCH_STATUSES",
    "RETRYABLE_ITEM_ERROR_CODES",
    "SUPPORTED_JOB_KINDS",
    "TERMINAL_BATCH_STATUSES",
    "BatchDeleteInProgress",
    "BatchInputUnavailable",
    "BatchItemUnstorable",
    "BatchLimitExceeded",
    "BatchOwnerUnavailable",
    "BatchStore",
    "EncodedResponse",
    "IdempotencyConflict",
    "IdempotencyTombstoned",
    "display_status_sql",
    "encode_response",
]
