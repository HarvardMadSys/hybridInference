"""Request content beside ``api_logs``: the content ring the log writers fill.

``api_logs`` keeps one row of metadata per request. What the request said and
got back goes to three tables the ``0045_api_log_content_ring`` migration
creates, list-partitioned into a ring of :data:`RING_SLOTS` day slots:

- ``api_log_content``: one row per request, keyed by its slot and its
  ``api_logs`` id (``log_id``): the hashes of its messages in order (or the
  prompt text, when the prompt is not a list of messages), the hash of its tool
  list, the response and the rest of the request body;
- ``api_log_messages``: each message once per slot, day and account;
- ``api_log_tool_sets``: each tool list once per slot, day and account.

A row's slot is its UTC day number modulo :data:`RING_SLOTS`
(``api_log_content_slot(timestamp)`` in SQL). A message is shared only by the
requests of one account (:func:`ring_user_key`) on one day, where nearly all the
repetition is: an agent resends its whole conversation every turn. A day
therefore expires whole, and an account's erasure removes exactly its own.

Read content through the ``api_logs_full`` view: ``api_logs`` column for column,
with ``prompt``, ``response``, ``request_payload`` and ``tools`` taken from the
row when it holds them (rows an earlier release wrote) and rebuilt from the
ring otherwise. The prompt comes back byte for byte: each message is stored as
``json.dumps`` of itself, and ``json.dumps`` of the list is those joined by
``", "`` between brackets, which is how the view joins them.

The service never expires content. A deployment that keeps a fixed window of
``api_logs`` deletes the old rows, then calls ``api_log_content_expire(cutoff)``,
which empties the slots of the days before *cutoff* (see the developer docs on
the database).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from serving.storage.utils import json_safe

if TYPE_CHECKING:
    import asyncpg

#: The ring's slots, as the migration created them (``0045_api_log_content_ring``).
RING_SLOTS = 16

#: Bytes of a body's SHA-256 kept as its key.
HASH_BYTES = 16


def content_hash(text: str) -> bytes:
    """The key a message or a tool list is stored under: the first 16 bytes of its SHA-256."""
    return hashlib.sha256(text.encode("utf-8")).digest()[:HASH_BYTES]


def ring_user_key(user_id: object, credential_owner_id: object) -> str | None:
    """The account a row's content is shared within, or None to keep it in the row.

    The row's ``user_id``, else the account behind its credential, else ``''``
    (a request no account made). An erasure purges the rows naming the account
    either way, and with them everything stored under this key. A row naming
    two different accounts keeps its content in its own columns instead, so
    that erasing either one removes it with the row.
    """
    user = user_id if isinstance(user_id, str) and user_id else None
    owner = credential_owner_id if isinstance(credential_owner_id, str) else None
    if user and owner and owner != user:
        return None
    return user or owner or ""


@dataclass(frozen=True)
class Prompt:
    """A request's prompt as it is stored: its messages one by one, or its text.

    ``messages`` holds ``json.dumps`` of each message, in order, when the
    prompt is a list of messages; ``text`` holds the prompt otherwise, as the
    ``api_logs.prompt`` column always has.
    """

    messages: tuple[str, ...] | None
    text: str | None

    @classmethod
    def of(cls, prompt: object) -> Prompt:
        """The stored form of *prompt* (null bytes already stripped)."""
        if isinstance(prompt, list) and all(isinstance(message, dict) for message in prompt):
            return cls(tuple(json.dumps(message) for message in prompt), None)
        return cls(None, json.dumps(prompt) if isinstance(prompt, list) else str(prompt))

    @property
    def column(self) -> str:
        """The prompt as ``api_logs.prompt`` holds it: ``json.dumps`` of the list, or the text."""
        if self.messages is not None:
            return "[" + ", ".join(self.messages) + "]"
        return self.text or ""


def tool_set(tools: object) -> tuple[str, bytes] | None:
    """A tool list's stored JSON and its key, or None for no tools.

    The JSON is what the ``tools`` column always held (non-finite numbers as
    ``null``). The key is over it with sorted keys, so two clients that order a
    tool's fields differently share one entry; ``jsonb`` stores both alike.
    """
    if not tools:
        return None
    safe = json_safe(tools)
    text = json.dumps(safe)
    try:
        canonical = json.dumps(safe, sort_keys=True)
    except TypeError:
        canonical = text
    return text, content_hash(canonical)


@dataclass(frozen=True)
class LogContent:
    """What one ``api_logs`` row stores besides its metadata, and where.

    ``user_key`` None means the row keeps its content in its own columns
    (:func:`ring_user_key`); otherwise it goes to the ring and the row's
    columns stay NULL.
    """

    user_key: str | None
    prompt: Prompt | None = None
    response: str | None = None
    request_payload: str | None = None
    tools: str | None = None
    tool_set_hash: bytes | None = None

    @classmethod
    def build(
        cls,
        *,
        user_id: object,
        credential_owner_id: object,
        prompt: Prompt | None,
        response: str | None,
        request_payload: str | None,
        tools: object,
    ) -> LogContent:
        """The content of a row naming *user_id* and *credential_owner_id*.

        *prompt*, *response* and *request_payload* are None when the row stores
        no text (full-content logging off); *tools* is the tool list as the
        request sent it, stored either way, as it always has been.
        """
        stored_tools = tool_set(tools)
        return cls(
            user_key=ring_user_key(user_id, credential_owner_id),
            prompt=prompt,
            response=response,
            request_payload=request_payload,
            tools=stored_tools[0] if stored_tools else None,
            tool_set_hash=stored_tools[1] if stored_tools else None,
        )

    @property
    def empty(self) -> bool:
        """Whether there is nothing to store."""
        return (
            self.prompt is None
            and self.response is None
            and self.request_payload is None
            and self.tools is None
        )

    @property
    def in_ring(self) -> bool:
        """Whether the content goes to the ring rather than the row's columns."""
        return self.user_key is not None and not self.empty

    def row_columns(self) -> tuple[str | None, str | None, str | None, str | None]:
        """``prompt``, ``response``, ``request_payload`` and ``tools`` as the ``api_logs`` row holds them."""
        if self.in_ring:
            return None, None, None, None
        prompt = self.prompt.column if self.prompt is not None else None
        return prompt, self.response, self.request_payload, self.tools

    def ring_params(self) -> tuple[Any, ...]:
        """The parameters of :func:`ring_ctes`, in its order."""
        messages = self.prompt.messages if self.prompt is not None else None
        hashes = [content_hash(message) for message in messages] if messages is not None else None
        # Each distinct message once, in the order of its hash: the order every
        # writer inserts in (see ring_ctes).
        distinct = sorted(dict(zip(hashes or (), messages or (), strict=True)).items())
        return (
            self.user_key,
            [key for key, _ in distinct],
            [body for _, body in distinct],
            hashes,
            self.prompt.text if self.prompt is not None else None,
            self.tool_set_hash,
            self.tools,
            self.response,
            self.request_payload,
        )


#: How many parameters :func:`ring_ctes` takes.
RING_PARAM_COUNT = 9


def ring_ctes(first: int) -> str:
    """The CTEs that store a new row's content, to follow a CTE ``inserted``.

    ``inserted`` is the ``api_logs`` insert, returning ``id`` and ``logged_at``
    (its timestamp); when it inserts nothing (a request id already logged, or an
    erasure fence), these store nothing either. The parameters are
    :meth:`LogContent.ring_params`, from ``$first`` on. The messages and the tool
    set are added unless the account already has them that day; the content
    row replaces any left behind under the same id.

    The messages go in in the order of their hashes. Two writes adding the same
    new messages each wait for the other's uncommitted row on a conflict, so in
    any other order they could each hold one the other waits for.
    """
    (
        user_key,
        hashes,
        bodies,
        prompt_hashes,
        prompt_text,
        tool_set_hash,
        tools,
        response,
        request_payload,
    ) = (f"${first + offset}" for offset in range(RING_PARAM_COUNT))
    return f""",
ring_row AS (
    SELECT id AS log_id, logged_at, api_log_content_slot(logged_at) AS slot,
           (logged_at AT TIME ZONE 'UTC')::date AS day
    FROM inserted
),
ring_messages AS (
    INSERT INTO api_log_messages (slot, day, user_key, hash, body)
    SELECT r.slot, r.day, {user_key}::text, m.hash, m.body
    FROM ring_row r, unnest({hashes}::bytea[], {bodies}::text[]) AS m(hash, body)
    ORDER BY m.hash
    ON CONFLICT DO NOTHING
),
ring_tool_set AS (
    INSERT INTO api_log_tool_sets (slot, day, user_key, hash, tools)
    SELECT r.slot, r.day, {user_key}::text, {tool_set_hash}::bytea, {tools}::jsonb
    FROM ring_row r
    WHERE {tool_set_hash}::bytea IS NOT NULL
    ON CONFLICT DO NOTHING
),
ring_content AS (
    INSERT INTO api_log_content (
        slot, day, log_id, logged_at, user_key, prompt_hashes, prompt_text,
        tool_set_hash, response, request_payload
    )
    SELECT r.slot, r.day, r.log_id, r.logged_at, {user_key}::text, {prompt_hashes}::bytea[],
           {prompt_text}::text, {tool_set_hash}::bytea, {response}::text,
           {request_payload}::jsonb
    FROM ring_row r
    ON CONFLICT (slot, log_id) DO UPDATE SET
        day = EXCLUDED.day, logged_at = EXCLUDED.logged_at, user_key = EXCLUDED.user_key,
        prompt_hashes = EXCLUDED.prompt_hashes, prompt_text = EXCLUDED.prompt_text,
        tool_set_hash = EXCLUDED.tool_set_hash, response = EXCLUDED.response,
        request_payload = EXCLUDED.request_payload
)"""


#: Deletes the content rows of the ``api_logs`` rows a CTE ``deleted`` removed
#: (``id`` and ``timestamp``), for a statement that deletes ``api_logs`` rows.
DELETED_ROWS_CONTENT_CTE = """
deleted_content AS (
    DELETE FROM api_log_content c
    USING deleted d
    WHERE c.slot = api_log_content_slot(d.timestamp) AND c.log_id = d.id
    RETURNING c.log_id
)"""

# The days each slot of the two shared tables holds, as first and last: each
# is one probe of the slot's primary key, which leads with (slot, day).
_SLOT_DAYS_SQL = f"""
SELECT g.slot,
       (SELECT min(m.day) FROM api_log_messages m WHERE m.slot = g.slot) AS messages_first,
       (SELECT max(m.day) FROM api_log_messages m WHERE m.slot = g.slot) AS messages_last,
       (SELECT min(t.day) FROM api_log_tool_sets t WHERE t.slot = g.slot) AS tool_sets_first,
       (SELECT max(t.day) FROM api_log_tool_sets t WHERE t.slot = g.slot) AS tool_sets_last
FROM (SELECT n::smallint AS slot FROM generate_series(0, {RING_SLOTS - 1}) AS n) g
"""

# An account's entries in the given (slot, day) groups: one range of each
# group's primary key, which reaches ``user_key`` after its slot and day.
_PURGE_SHARED_SQL = """
DELETE FROM {table} x
USING unnest($1::smallint[], $2::date[]) AS g(slot, day)
WHERE x.slot = g.slot AND x.day = g.day AND x.user_key = $3
"""

_PURGE_CONTENT_SQL = "DELETE FROM api_log_content WHERE user_key = $1"


def _row_count(status: str) -> int:
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        return 0


def _groups(first: dt.date | None, last: dt.date | None, slot: int) -> list[tuple[int, dt.date]]:
    """Every day from *first* to *last* a slot can hold: they are :data:`RING_SLOTS` days apart."""
    if first is None or last is None:
        return []
    days = (last - first).days
    return [(slot, first + dt.timedelta(days=d)) for d in range(0, days + 1, RING_SLOTS)]


async def purge_account(conn: asyncpg.Connection, user_key: str) -> dict[str, int]:
    """Delete everything the ring keeps under *user_key*; the counts, by table.

    For the hard delete, in its transaction, after the account's ``api_logs``
    rows and their content rows are gone: this also takes content rows whose
    ``api_logs`` row was deleted before (a prune that has not expired its days
    yet), and every message and tool set of the account, including those no
    request refers to any more. ``''`` (requests no account made) is never
    purged.
    """
    if not user_key:
        return {}
    counts = {"api_log_content": _row_count(await conn.execute(_PURGE_CONTENT_SQL, user_key))}
    bounds = await conn.fetch(_SLOT_DAYS_SQL)
    for table, prefix in (("api_log_messages", "messages"), ("api_log_tool_sets", "tool_sets")):
        groups = [
            group
            for row in bounds
            for group in _groups(row[f"{prefix}_first"], row[f"{prefix}_last"], row["slot"])
        ]
        if not groups:
            counts[table] = 0
            continue
        slots, days = zip(*groups, strict=True)
        status = await conn.execute(
            _PURGE_SHARED_SQL.format(table=table), list(slots), list(days), user_key
        )
        counts[table] = _row_count(status)
    return counts
