"""Persistence for OpenAI Responses API objects.

The Responses API is stateful: when ``store`` is true (the default) a response
is saved and can be fetched via ``GET /v1/responses/{id}`` or chained into a
follow-up request via ``previous_response_id``. This is a small, self-contained
store over the same Postgres pool used by the rest of the gateway — kept
separate from the ``OperationalStore`` ABC so the (cached, auth-hot) operational
contract is untouched.

Two JSON columns are kept per row:

- ``response`` — the full Responses object returned to the client (served
  verbatim by ``GET``).
- ``messages`` — the cumulative chat-completions message list **including** this
  turn's assistant output and **excluding** any system/instructions message, so
  a ``previous_response_id`` follow-up can replay the conversation in O(1)
  without walking a chain.

Each row holds the whole conversation so far, so a chain of turns stores its
early turns again in every later row. Two limits bound that:

- A stored response is kept for :data:`RETENTION_DAYS` (30) days from when it
  was created, as OpenAI keeps them by default, then purged by an hourly job
  (:func:`register_retention_job`). A chain still being continued is unaffected:
  its newest row carries the whole conversation.
- A conversation is continued with ``store`` on only while its stored
  ``messages`` are no larger than a request body may be
  (``serving.servers.routers.responses``), so no row grows past that by more
  than one turn.

When no database is configured the store is simply absent (``None`` in
``AppServices``) and statefulness degrades gracefully: ``store`` becomes a
no-op and ``previous_response_id`` / ``GET`` return 404.
"""

from __future__ import annotations

import json
import time
from datetime import UTC
from typing import Any

from serving.experiments import isolation
from serving.storage.erasure_fence import fence_account_digest, lock_fence_keys_shared
from serving.storage.pools import GENERAL_ACQUIRE_TIMEOUT_SEC, request_connection
from serving.storage.utils import command_tag_count, replace_refused_text
from serving.utils.logging import get_logger

logger = get_logger(__name__)

#: How long a stored response is kept, from when it was created: the Responses
#: API's default retention.
RETENTION_DAYS = 30

#: Responses deleted per statement by :func:`purge_expired`.
PURGE_BATCH = 1000

#: Responses one statement of an account's hard delete removes. Each row holds the
#: whole conversation so far, megabytes of it for a long one.
_ERASE_SLICE_ROWS = 200

# One slice of an account's responses. In the order of ``idx_openai_responses_user``:
# left to its estimates, the planner reads the table for a heavy account, and all of
# it to find that no row is left. A row is locked as it is picked, so one that the
# expiry purge takes meanwhile is passed over, and a short slice is the last.
_ERASE_SLICE_SQL = """
DELETE FROM openai_responses
WHERE id = ANY(ARRAY(
    SELECT id FROM openai_responses
    WHERE user_id = $1
    ORDER BY created_at DESC
    LIMIT $2
    FOR UPDATE
))
"""

# Up to ``$2`` responses created more than ``$1`` days ago. The table has no
# index on ``created_at`` alone, and ``idx_openai_responses_user`` is
# ``(user_id, created_at DESC)``: the recursive part walks that index from one
# owner to the next (a loose index scan), and each owner's expired responses are
# a range of it. So a run reads the index, once per owner, and the rows it
# deletes -- never the whole table, whose rows carry whole conversations.
_PURGE_SQL = """
DELETE FROM openai_responses
WHERE id = ANY(ARRAY(
    WITH RECURSIVE owners AS (
        (SELECT user_id FROM openai_responses ORDER BY user_id LIMIT 1)
        UNION ALL
        SELECT (
            SELECT r.user_id FROM openai_responses AS r
            WHERE r.user_id > owners.user_id
            ORDER BY r.user_id
            LIMIT 1
        )
        FROM owners
        WHERE owners.user_id IS NOT NULL
    )
    SELECT expired.id
    FROM owners
    CROSS JOIN LATERAL (
        SELECT r.id FROM openai_responses AS r
        WHERE r.user_id = owners.user_id
          AND r.created_at < now() - make_interval(days => $1)
        LIMIT $2
    ) AS expired
    LIMIT $2
))
"""

#: Minute past the hour the purge runs, clear of the rollups (5, 10, 15, 20, 25).
_PURGE_MINUTE = 40

_SAVE_COLUMNS = "id, user_id, response, messages, previous_response_id, model"
_SAVE_VALUES = "$1, $2, $3::jsonb, $4::jsonb, $5, $6"
_SAVE_CONFLICT = """
ON CONFLICT (id) DO UPDATE SET
    response = EXCLUDED.response,
    messages = EXCLUDED.messages,
    previous_response_id = EXCLUDED.previous_response_id,
    model = EXCLUDED.model
"""

_SAVE_SQL = (
    f"INSERT INTO openai_responses ({_SAVE_COLUMNS}) VALUES ({_SAVE_VALUES}){_SAVE_CONFLICT}"
)

# The save and its erasure-fence check in one statement, as an api_logs row is
# written (serving.storage.erasure_fence): the row goes in only when no
# tombstone covers its owner ($7), and the statement answers whether one did.
# Run after the statement that took the owner's shared fence lock.
_FENCED_SAVE_SQL = f"""
WITH fence AS (
    SELECT EXISTS (SELECT 1 FROM erasure_fence WHERE account_digest = ANY($7::text[])) AS hit
),
saved AS (
    INSERT INTO openai_responses ({_SAVE_COLUMNS})
    SELECT {_SAVE_VALUES} FROM fence WHERE NOT fence.hit
    {_SAVE_CONFLICT}
)
SELECT hit FROM fence
"""


def _storable(response_id: str) -> bool:
    """Whether PostgreSQL text can hold *response_id*: no null byte, no lone surrogate.

    The id is the client's. One that cannot be stored names no response, and as
    a statement's argument it raises.
    """
    return replace_refused_text(response_id) == response_id


class ResponseStore:
    """Postgres-backed store for Responses API objects."""

    def __init__(
        self, pool: Any, *, persist_enabled: bool = True, fence_secret: str | None = None
    ) -> None:
        """Wrap an asyncpg pool.

        ``persist_enabled`` gates *writes* only: when False (DB privacy mode)
        :meth:`save` is a no-op, but reads, deletes and the hard-delete purge
        still operate so existing rows remain retrievable and wipeable.

        With ``fence_secret`` (the erasure fence's, as the log store has it),
        :meth:`save` checks the erasure fence first and stores nothing for an
        account that was hard-deleted.
        """
        self._pool = pool
        self.persist_enabled = persist_enabled
        self._fence_secret = fence_secret

    def _connection(self) -> Any:
        """A connection for a call made while serving a request, waited for a bounded time.

        The store shares the general pool with the log writers, batch work and
        rollups. A load or save waits at most
        :data:`~serving.storage.pools.GENERAL_ACQUIRE_TIMEOUT_SEC` for one, then
        raises :class:`~serving.storage.pools.DatabaseBusyError` (a 503 with
        ``Retry-After``) instead of hanging the request behind slow work.
        """
        return request_connection(self._pool, timeout=GENERAL_ACQUIRE_TIMEOUT_SEC)

    async def save(
        self,
        *,
        response_id: str,
        user_id: str,
        response: dict[str, Any],
        messages: list[dict[str, Any]],
        previous_response_id: str | None = None,
        model: str | None = None,
    ) -> None:
        """Persist (or replace) a response and its cumulative conversation.

        Nothing is stored for a hard-deleted account. A stream that was still
        running when its account was erased saves its turn when it ends, after
        the hard delete purged this table: with a fence secret, the save takes
        the account's shared fence lock and checks its tombstone, as an
        ``api_logs`` write does (:mod:`serving.storage.erasure_fence`). Either
        the save commits before the hard delete establishes the tombstone --
        and the hard delete purges this table after that -- or it sees the
        tombstone and stores nothing. Nothing is stored under an experiment's
        shadow, which keeps no turn (:mod:`serving.experiments.isolation`).
        """
        if isolation.breach(isolation.RESPONSE_SAVE):
            return
        if not self.persist_enabled:
            return
        args = (
            response_id,
            user_id,
            json.dumps(replace_refused_text(response)),
            json.dumps(replace_refused_text(messages)),
            previous_response_id,
            model,
        )
        fence_keys = (
            [fence_account_digest(user_id, self._fence_secret)]
            if self._fence_secret and user_id
            else []
        )
        async with self._connection() as conn:
            if not fence_keys:
                await conn.execute(_SAVE_SQL, *args)
                return
            async with conn.transaction():
                await lock_fence_keys_shared(conn, fence_keys)
                fenced = await conn.fetchval(_FENCED_SAVE_SQL, *args, fence_keys)
        if fenced:
            logger.info("Response %s not stored: its account was erased", response_id)

    async def get_response(self, response_id: str, *, user_id: str) -> bytes | None:
        """*user_id*'s stored Responses object *response_id*, as JSON text, or ``None``.

        What ``GET /v1/responses/{id}`` serves, verbatim. The owner is matched in
        the statement, and the conversation stored beside the object -- which
        can be as large as a request body -- is neither read nor decoded.
        """
        if not _storable(response_id):
            return None
        async with self._connection() as conn:
            value = await conn.fetchval(
                "SELECT response FROM openai_responses WHERE id = $1 AND user_id = $2",
                response_id,
                user_id,
            )
        return None if value is None else _json_text(value)

    async def get_conversation(self, response_id: str, *, user_id: str) -> tuple[Any, int] | None:
        """*user_id*'s stored conversation for *response_id*, and its size; ``None`` if none.

        For a ``previous_response_id`` follow-up. The conversation comes back as
        asyncpg hands it, undecoded (:func:`decode_conversation`), and its size
        is that of its JSON text in bytes, measured in the statement
        (``octet_length``), so a caller can refuse an oversized one before it
        decodes anything. The owner is matched in the statement.
        """
        if not _storable(response_id):
            return None
        async with self._connection() as conn:
            row = await conn.fetchrow(
                "SELECT messages, octet_length(messages::text) AS messages_bytes "
                "FROM openai_responses WHERE id = $1 AND user_id = $2",
                response_id,
                user_id,
            )
        if row is None:
            return None
        return row["messages"], int(row["messages_bytes"])

    async def conversation_size(self, response_id: str, *, user_id: str) -> int | None:
        """The size :meth:`get_conversation` reports, without the conversation; ``None`` if none.

        What admission counts of a ``previous_response_id`` follow-up before it
        runs. The owner is matched in the statement.
        """
        if not _storable(response_id):
            return None
        async with self._connection() as conn:
            size = await conn.fetchval(
                "SELECT octet_length(messages::text) FROM openai_responses "
                "WHERE id = $1 AND user_id = $2",
                response_id,
                user_id,
            )
        return None if size is None else int(size)

    async def delete(self, response_id: str, *, user_id: str) -> bool:
        """Delete *user_id*'s stored response; True when a row was removed."""
        if not _storable(response_id):
            return False
        async with self._connection() as conn:
            result = await conn.execute(
                "DELETE FROM openai_responses WHERE id = $1 AND user_id = $2",
                response_id,
                user_id,
            )
        return command_tag_count(result) > 0

    async def delete_user_responses(self, user_id: str) -> int:
        """Delete every stored response owned by a user; return the row count.

        Used by the admin hard-delete flow to purge a user's conversation data
        (full ``response`` + cumulative ``messages`` JSONB) from this table,
        which is owned neither by the ``OperationalStore`` nor the ``LogStore``.
        A slice at a time, each committed: a statement that times out undoes
        everything it did, so what a failed run deleted stays deleted, and the
        next one goes on from there.
        """
        deleted = 0
        count = _ERASE_SLICE_ROWS
        async with self._pool.acquire() as conn:
            while count == _ERASE_SLICE_ROWS:
                count = command_tag_count(
                    await conn.execute(_ERASE_SLICE_SQL, user_id, _ERASE_SLICE_ROWS)
                )
                deleted += count
        return deleted


async def purge_expired(
    pool: Any, *, retention_days: int = RETENTION_DAYS, batch: int = PURGE_BATCH
) -> int:
    """Delete the responses created more than *retention_days* ago; return how many.

    In statements of at most *batch* rows, until one finds fewer, so none holds
    many locks or runs long; each takes a pooled connection only for itself.
    """
    purged = 0
    while True:
        async with pool.acquire() as conn:
            deleted = command_tag_count(await conn.execute(_PURGE_SQL, retention_days, batch))
        purged += deleted
        if deleted < batch:
            return purged


async def retention_job(pool: Any) -> None:
    """The hourly purge, for the scheduler: never raises."""
    started_at = time.monotonic()
    purged = 0
    outcome = "error"
    try:
        purged = await purge_expired(pool)
        outcome = "ok"
    except Exception:
        logger.exception("responses_retention failed")
    finally:
        logger.info(
            "responses_retention: purged=%d duration_ms=%d outcome=%s",
            purged,
            int((time.monotonic() - started_at) * 1000),
            outcome,
        )


def register_retention_job(scheduler: Any, pool: Any) -> None:
    """Register the hourly purge of expired responses on the existing AsyncIOScheduler."""
    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        retention_job,
        trigger=CronTrigger(minute=_PURGE_MINUTE, timezone=UTC),
        args=[pool],
        id="responses_retention",
        replace_existing=True,
        misfire_grace_time=600,
        coalesce=True,
        max_instances=1,
    )
    logger.info("responses_retention: registered on scheduler (cron minute=%d)", _PURGE_MINUTE)


def _json_text(value: Any) -> bytes:
    """A JSON column as UTF-8 JSON text, however asyncpg handed it back."""
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    return json.dumps(value).encode()


def decode_conversation(value: Any) -> list[dict[str, Any]]:
    """A conversation :meth:`ResponseStore.get_conversation` returned, as a message list."""
    messages = _load_json(value)
    return messages if isinstance(messages, list) else []


def _load_json(value: Any) -> Any:
    """Decode a JSONB column that asyncpg may hand back as str or object."""
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError):
            # Invalid JSON in a JSONB column signals data corruption (manual
            # edit / migration bug); surface it rather than silently dropping.
            logger.warning("Failed to decode openai_responses JSON column", exc_info=True)
            return None
    return value
