"""Store request content in a ring of day slots beside ``api_logs``, each message once a day.

``api_logs`` held the whole conversation, the response, the request body and
the tool list on every row. Agent traffic resends its history on every turn,
so nearly every row repeated the one before it (#2060), and the daily prune of
a fixed window deleted tens of gigabytes of TOAST and vacuumed them again
(#2065). This revision adds the place the gateway writes content to instead:

- ``api_log_content``: one row per request, keyed by ``(slot, log_id)``, where
  ``log_id`` is the ``api_logs`` id. It holds the request's ordered message
  hashes (``prompt_hashes``), or the prompt text when the prompt was not a list
  of messages (``prompt_text``), the hash of its tool list, the response and the
  request body;
- ``api_log_messages``: each message once per ``(slot, day, user_key)``;
- ``api_log_tool_sets``: each tool list once per ``(slot, day, user_key)``.

All three are list-partitioned by ``slot``, the row's UTC day number modulo
:data:`SLOTS` (``api_log_content_slot``), into :data:`SLOTS` partitions each
(``<table>_s00`` to ``<table>_s15``), all created here: the gateway issues no
DDL. ``user_key`` is the account the row names (its ``user_id``, else its
credential owner, else ``''``). Sharing a message only within one day and one
account keeps erasure exact and lets a day expire whole without breaking a
reference.

``api_logs_full`` is ``api_logs`` column for column, in the database's own
order, with ``prompt``, ``response``, ``request_payload`` and ``tools`` taken
from the row when it holds them and rebuilt from the ring otherwise. The prompt
comes back byte for byte: each message is stored as ``json.dumps`` of itself
and the view joins them with ``', '`` between brackets, as ``json.dumps`` of the
list does. Each column is its own subquery on the content row's slot and id,
so a reader that selects none of them pays nothing, and a single row reads one
partition. A later revision that adds a column to ``api_logs`` rebuilds the
view the same way.

``api_log_content_expire(cutoff)`` removes every day before *cutoff*. A slot
that holds nothing newer is emptied with ``TRUNCATE``, which writes almost no
WAL and leaves nothing to vacuum; a slot that also holds a newer day (the ring
wrapped, after a prune that stalled for a week or more), one a reader is
using, and the slots of today and tomorrow, which request logging fills, have
only the old days deleted. The service never calls it: a deployment that
prunes ``api_logs`` calls it after deleting the rows.

Expand only. The release before this one never reads the new objects and keeps
writing content into ``api_logs``, which the view still returns. Content the
new release wrote is not in ``api_logs``, so an older release shows none for
those rows after a rollback.

Revision ID: 0044_api_log_content_ring
Revises: 0043_keyless_providers
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import op

revision = "0044_api_log_content_ring"
down_revision = "0043_keyless_providers"
branch_labels = None
depends_on = None
compatibility = "expand"

#: The ring's slots: a row's slot is its UTC day number modulo this. It bounds
#: the retention a deployment can keep (two fewer days, for headroom) and is
#: fixed here; a different count is a new revision.
SLOTS = 16

#: The three tables of the ring, each list-partitioned by ``slot``.
CONTENT, MESSAGES, TOOL_SETS = "api_log_content", "api_log_messages", "api_log_tool_sets"


def partition(table: str, slot: int) -> str:
    """The name of *table*'s partition for *slot*."""
    return f"{table}_s{slot:02d}"


#: A row's slot. Immutable, so the planner inlines it and prunes partitions with it.
SLOT_FUNCTION = f"""
CREATE OR REPLACE FUNCTION api_log_content_slot(ts timestamptz) RETURNS smallint
LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$ SELECT (((((ts AT TIME ZONE 'UTC')::date - DATE '1970-01-01') % {SLOTS}) + {SLOTS})
              % {SLOTS})::smallint $$
"""

TABLES: tuple[str, ...] = (
    f"""CREATE TABLE IF NOT EXISTS {CONTENT} (
        slot SMALLINT NOT NULL,
        day DATE NOT NULL,
        log_id BIGINT NOT NULL,
        user_key TEXT NOT NULL,
        prompt_hashes BYTEA[],
        prompt_text TEXT,
        tool_set_hash BYTEA,
        response TEXT,
        request_payload JSONB,
        PRIMARY KEY (slot, log_id)
    ) PARTITION BY LIST (slot)""",
    f"""CREATE TABLE IF NOT EXISTS {MESSAGES} (
        slot SMALLINT NOT NULL,
        day DATE NOT NULL,
        user_key TEXT NOT NULL,
        hash BYTEA NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY (slot, day, user_key, hash)
    ) PARTITION BY LIST (slot)""",
    f"""CREATE TABLE IF NOT EXISTS {TOOL_SETS} (
        slot SMALLINT NOT NULL,
        day DATE NOT NULL,
        user_key TEXT NOT NULL,
        hash BYTEA NOT NULL,
        tools JSONB NOT NULL,
        PRIMARY KEY (slot, day, user_key, hash)
    ) PARTITION BY LIST (slot)""",
)

PARTITIONS: tuple[str, ...] = tuple(
    f"CREATE TABLE IF NOT EXISTS {partition(table, slot)} "
    f"PARTITION OF {table} FOR VALUES IN ({slot})"
    for table in (CONTENT, MESSAGES, TOOL_SETS)
    for slot in range(SLOTS)
)

#: The content row's own indexes: by day for expiry, by account for erasure.
INDEXES: tuple[str, ...] = (
    f"CREATE INDEX IF NOT EXISTS idx_{CONTENT}_day ON {CONTENT} (day)",
    f"CREATE INDEX IF NOT EXISTS idx_{CONTENT}_user ON {CONTENT} (user_key)",
)

#: The content row of the ``api_logs`` row ``l``: its slot and its id.
_ROW = 'c.slot = api_log_content_slot(l."timestamp") AND c.log_id = l.id'

#: What ``api_logs_full`` shows for each content column: the row's own value,
#: else the value rebuilt from the ring. Each message is one lookup of the
#: primary key (``LIMIT 1`` keeps the planner from joining the account's whole
#: day instead). A prompt with a message missing from the ring reads as NULL,
#: never as a shorter conversation.
REBUILT: dict[str, str] = {
    "prompt": f"""COALESCE(l.prompt, (
        SELECT CASE
            WHEN c.prompt_hashes IS NULL THEN c.prompt_text
            ELSE (
                SELECT CASE WHEN count(*) = count(b.body)
                    THEN '[' || COALESCE(string_agg(b.body, ', ' ORDER BY p.ord), '') || ']'
                END
                FROM unnest(c.prompt_hashes) WITH ORDINALITY AS p(hash, ord)
                LEFT JOIN LATERAL (
                    SELECT m.body FROM {MESSAGES} m
                    WHERE m.slot = c.slot AND m.day = c.day
                      AND m.user_key = c.user_key AND m.hash = p.hash
                    LIMIT 1
                ) b ON TRUE
            )
        END
        FROM {CONTENT} c WHERE {_ROW}
    ))""",
    "response": f"COALESCE(l.response, (SELECT c.response FROM {CONTENT} c WHERE {_ROW}))",
    "request_payload": (
        f"COALESCE(l.request_payload, (SELECT c.request_payload FROM {CONTENT} c WHERE {_ROW}))"
    ),
    "tools": f"""COALESCE(l.tools, (
        SELECT t.tools FROM {CONTENT} c
        JOIN {TOOL_SETS} t
          ON t.slot = c.slot AND t.day = c.day
         AND t.user_key = c.user_key AND t.hash = c.tool_set_hash
        WHERE {_ROW}
    ))""",
}

#: ``api_logs_full``, built from ``api_logs``' columns as this database has them,
#: in its order: the rebuilt expression for a content column, the column itself
#: for every other.
VIEW = (
    """
DO $view$
DECLARE
    columns text;
BEGIN
    SELECT string_agg(
        CASE a.attname """
    + "".join(
        f"\n            WHEN '{name}' THEN $expr${expression} AS {name}$expr$"
        for name, expression in REBUILT.items()
    )
    + """
            ELSE format('l.%I', a.attname)
        END, ', ' ORDER BY a.attnum)
    INTO columns
    FROM pg_attribute a
    WHERE a.attrelid = 'api_logs'::regclass AND a.attnum > 0 AND NOT a.attisdropped;
    EXECUTE 'CREATE OR REPLACE VIEW api_logs_full AS SELECT ' || columns || ' FROM api_logs l';
END
$view$
"""
)

#: Remove every day before *cutoff*: per slot, ``TRUNCATE`` when nothing newer
#: is in it, else ``DELETE`` of the old days. ``TRUNCATE`` needs the slot's
#: three partitions to itself: it waits for them at most
#: :data:`EXPIRE_LOCK_SECONDS`, never queueing behind a reader (``NOWAIT``,
#: retried), and deletes instead when a reader keeps them. Under that lock no
#: writer can add a newer day before the slot is emptied. The slots of today and
#: tomorrow (UTC), which writers fill or are about to, are only ever deleted
#: from: a lock on them would hold up every request's log write until the
#: caller commits. With a window of 14 days or less they hold nothing older
#: anyway. ``rows`` is the number of requests whose content was removed.
EXPIRE_LOCK_SECONDS = 3

EXPIRE_FUNCTION = f"""
CREATE OR REPLACE FUNCTION api_log_content_expire(cutoff date)
RETURNS TABLE (slot smallint, action text, rows bigint)
LANGUAGE plpgsql AS $fn$
#variable_conflict use_column
DECLARE
    s smallint;
    parts text;
    content_part text;
    has_old boolean;
    has_new boolean;
    locked boolean;
    deadline timestamptz;
    removed bigint;
BEGIN
    IF cutoff IS NULL THEN
        RAISE EXCEPTION 'api_log_content_expire needs a cutoff day';
    END IF;
    FOR i IN 0..{SLOTS - 1} LOOP
        s := i;
        content_part := format('{CONTENT}_s%s', lpad(s::text, 2, '0'));
        parts := format('%I, %I, %I', content_part,
                        format('{MESSAGES}_s%s', lpad(s::text, 2, '0')),
                        format('{TOOL_SETS}_s%s', lpad(s::text, 2, '0')));
        has_old := EXISTS (SELECT 1 FROM {CONTENT} c WHERE c.slot = s AND c.day < cutoff)
                OR EXISTS (SELECT 1 FROM {MESSAGES} m WHERE m.slot = s AND m.day < cutoff)
                OR EXISTS (SELECT 1 FROM {TOOL_SETS} t WHERE t.slot = s AND t.day < cutoff);
        CONTINUE WHEN NOT has_old;

        locked := false;
        deadline := clock_timestamp() + interval '{EXPIRE_LOCK_SECONDS} seconds';
        WHILE s <> api_log_content_slot(now())
              AND s <> api_log_content_slot(now() + interval '1 day') LOOP
            BEGIN
                EXECUTE 'LOCK TABLE ' || parts || ' IN ACCESS EXCLUSIVE MODE NOWAIT';
                locked := true;
            EXCEPTION WHEN lock_not_available THEN
                locked := false;
            END;
            EXIT WHEN locked OR clock_timestamp() >= deadline;
            PERFORM pg_sleep(0.05);
        END LOOP;

        has_new := EXISTS (SELECT 1 FROM {CONTENT} c WHERE c.slot = s AND c.day >= cutoff)
                OR EXISTS (SELECT 1 FROM {MESSAGES} m WHERE m.slot = s AND m.day >= cutoff)
                OR EXISTS (SELECT 1 FROM {TOOL_SETS} t WHERE t.slot = s AND t.day >= cutoff);
        IF locked AND NOT has_new THEN
            EXECUTE format('SELECT count(*) FROM %I', content_part) INTO removed;
            EXECUTE 'TRUNCATE ' || parts;
            action := 'truncate';
        ELSE
            DELETE FROM {CONTENT} c WHERE c.slot = s AND c.day < cutoff;
            GET DIAGNOSTICS removed = ROW_COUNT;
            DELETE FROM {MESSAGES} m WHERE m.slot = s AND m.day < cutoff;
            DELETE FROM {TOOL_SETS} t WHERE t.slot = s AND t.day < cutoff;
            action := 'delete';
        END IF;
        slot := s;
        rows := removed;
        RETURN NEXT;
    END LOOP;
END
$fn$
"""

COMMENTS: tuple[str, ...] = (
    "COMMENT ON VIEW api_logs_full IS "
    "'api_logs with prompt, response, request_payload and tools rebuilt from the "
    "content ring (api_log_content, api_log_messages, api_log_tool_sets); read "
    "request content here'",
    "COMMENT ON FUNCTION api_log_content_expire(date) IS "
    "'Remove request content of every UTC day before the cutoff: truncate a slot "
    "holding only older days, delete those days from one that wrapped. Call after "
    "deleting the api_logs rows of those days.'",
    f"COMMENT ON TABLE {CONTENT} IS "
    "'Request content by api_logs id (log_id), in a ring of day slots; read it "
    "through api_logs_full'",
)

#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = (
    SLOT_FUNCTION,
    *TABLES,
    *PARTITIONS,
    *INDEXES,
    VIEW,
    EXPIRE_FUNCTION,
    *COMMENTS,
)


def upgrade() -> None:
    """Add the ring's tables, its view and its two functions."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep everything: earlier code never reads the ring, and the view only adds to ``api_logs``.

    ``upgrade`` adds each object only when missing, or replaces it with the same
    definition, so going back up after a downgrade still works and finds the
    content written meanwhile.
    """
