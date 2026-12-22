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
list does. Each column is its own subquery on the content row's slot and id, so a reader
that selects none of them pays nothing, and a single row reads one partition.
A later revision that adds a column to ``api_logs`` rebuilds the view the same
way; removing a column or changing a column's type requires dropping and
recreating ``api_logs_full`` in the same transaction (``CREATE OR REPLACE VIEW``
can only append columns) and re-granting ``SELECT`` to any role that had it.

``api_log_content_expire(cutoff)`` removes every day before *cutoff* (refusing
a *cutoff* after today UTC). A slot that holds nothing newer is emptied with
``TRUNCATE``, which writes almost no WAL and leaves nothing to vacuum; a slot
that also holds a newer day (the ring wrapped, after a prune that stalled for a
week or more), one a reader is using, and the slots of today and tomorrow UTC,
which request logging fills, have only the old days deleted (never holding an
exclusive lock during row-by-row deletion). The service never calls it: a
deployment that prunes ``api_logs`` calls it in its own short transaction after
deleting the rows.

Expand only. The release before this one never reads the new objects and keeps
writing content into ``api_logs``, which the view still returns. Content the
new release wrote is not in ``api_logs``, so an older release shows none for
those rows after a rollback. Once the content ring holds data, statement-level
triggers refuse permanent account erasure from an older release (one that does
not declare ``hybridinference.ring_erasure = 'on'``) so it cannot report
success while leaving ring content behind. ``user_usage_daily_coverage`` gains
``content_ring_aware`` (default ``FALSE``) so any completed day an older
release filled during a rollback is automatically recounted once a ring-aware
release returns while the day's content is still in the ring.

Revision ID: 0045_api_log_content_ring
Revises: 0044_route_override_revisions
Create Date: 2026-12-12
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0045_api_log_content_ring"
down_revision = "0044_route_override_revisions"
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
        logged_at TIMESTAMPTZ,
        user_key TEXT NOT NULL,
        prompt_hashes BYTEA[],
        prompt_text TEXT,
        tool_set_hash BYTEA,
        response TEXT,
        request_payload JSONB,
        PRIMARY KEY (slot, log_id)
    ) PARTITION BY LIST (slot)""",
    f"ALTER TABLE {CONTENT} ADD COLUMN IF NOT EXISTS logged_at TIMESTAMPTZ",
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

#: The content row's own indexes: by day for expiry, by account for erasure,
#: and timestamp-ordered partial indexes over rows with a stored
#: ``request_payload`` so sampling readers (Usage Insights, user portraits)
#: draw the most recent candidates by timestamp set-wise without probing every
#: partition row by row. When full content storage is off, both partial indexes
#: stay empty.
INDEXES: tuple[str, ...] = (
    f"DROP INDEX IF EXISTS idx_{CONTENT}_payload_user",
    f"DROP INDEX IF EXISTS idx_{CONTENT}_payload_log",
    f"CREATE INDEX IF NOT EXISTS idx_{CONTENT}_day ON {CONTENT} (day)",
    f"CREATE INDEX IF NOT EXISTS idx_{CONTENT}_user ON {CONTENT} (user_key)",
    f"CREATE INDEX IF NOT EXISTS idx_{CONTENT}_payload_user_ts "
    f"ON {CONTENT} (user_key, logged_at DESC) WHERE request_payload IS NOT NULL",
    f"CREATE INDEX IF NOT EXISTS idx_{CONTENT}_payload_ts "
    f"ON {CONTENT} (logged_at DESC) WHERE request_payload IS NOT NULL AND user_key <> ''",
)

#: Zero-write-cost partial indexes on ``api_logs`` for legacy/inline rows that
#: still carry ``request_payload`` directly on the table (built ``CONCURRENTLY``
#: outside the revision's transaction, as in ``0010_storage_indexes``). New ring
#: writes leave ``api_logs.request_payload`` NULL so they never touch these
#: indexes, and once pre-upgrade rows age out both shrink to a single empty page
#: so sampling queries never scan ``api_logs``.
CONCURRENT_INDEXES: dict[str, str] = {
    "idx_api_logs_inline_payload_ts": (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_api_logs_inline_payload_ts "
        "ON api_logs (timestamp DESC) "
        "WHERE request_payload IS NOT NULL AND user_id IS NOT NULL"
    ),
    "idx_api_logs_inline_payload_user_ts": (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_api_logs_inline_payload_user_ts "
        "ON api_logs (user_id, timestamp DESC) "
        "WHERE request_payload IS NOT NULL"
    ),
}

#: Whether the index *name* exists but was left invalid by an interrupted build.
INVALID_INDEX_SQL = "SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"

#: Mark whether a completed ``user_usage_daily`` day was counted with access to
#: the content ring. Older releases omit this column on insert, leaving it
#: ``FALSE``; when a ring-aware release resumes, any such day that still has
#: ring-stored tool sets is automatically recounted. Pre-existing days that have
#: no ring-stored tool sets are marked ``TRUE`` right away so live Users queries
#: do not keep probing the ring for historical pre-ring days, while a rollback
#: day with ring-stored tool sets remains ``FALSE`` even if this revision runs
#: again after a downgrade.
ROLLUP_COVERAGE_COLUMN = f"""
DO $$
BEGIN
    IF to_regclass('user_usage_daily_coverage') IS NOT NULL THEN
        ALTER TABLE user_usage_daily_coverage
            ADD COLUMN IF NOT EXISTS content_ring_aware BOOLEAN NOT NULL DEFAULT FALSE;
        UPDATE user_usage_daily_coverage c
        SET content_ring_aware = TRUE
        WHERE NOT c.content_ring_aware
          AND NOT EXISTS (
              SELECT 1 FROM {CONTENT} r
              WHERE r.slot = api_log_content_slot((c.day::timestamp AT TIME ZONE 'UTC'))
                AND r.day = c.day
                AND r.tool_set_hash IS NOT NULL
          );
    END IF;
END
$$
"""

#: Gate permanent account erasure from older releases once the content ring has
#: data. An older worker's ``hard_delete_user_data`` inserts into
#: ``erasure_fence`` and then deletes from ``api_logs`` in the same transaction
#: without setting ``hybridinference.ring_erasure = 'on'`` and without purging
#: the ring. These statement-level triggers fire once per statement (never per
#: row), immediately no-op on non-erasure deletes such as daily prune or
#: clear-errors, allow older erasures while the ring is still empty, and fail
#: closed once the ring holds content so no tombstone is committed while
#: identifiable ring data remains.
ERASURE_GATE_FUNCTIONS: tuple[str, ...] = (
    """
CREATE OR REPLACE FUNCTION api_log_ring_mark_erasure_tx() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('hybridinference.erasure_tx', '1', true);
    RETURN NULL;
END
$$
""",
    f"""
CREATE OR REPLACE FUNCTION api_log_ring_guard_erasure() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF current_setting('hybridinference.erasure_tx', true) IS DISTINCT FROM '1' THEN
        RETURN NULL;
    END IF;
    IF current_setting('hybridinference.ring_erasure', true) = 'on' THEN
        RETURN NULL;
    END IF;
    IF EXISTS (SELECT 1 FROM {CONTENT} LIMIT 1)
       OR EXISTS (SELECT 1 FROM {MESSAGES} LIMIT 1)
       OR EXISTS (SELECT 1 FROM {TOOL_SETS} LIMIT 1) THEN
        RAISE EXCEPTION
            'permanent account deletion requires a release that purges the content ring '
            '(api_log_content, api_log_messages, api_log_tool_sets)';
    END IF;
    RETURN NULL;
END
$$
""",
)

ERASURE_GATE_TRIGGERS = """
DO $$
BEGIN
    IF to_regclass('erasure_fence') IS NOT NULL THEN
        CREATE OR REPLACE TRIGGER trg_erasure_fence_mark_ring_tx
            BEFORE INSERT ON erasure_fence
            FOR EACH STATEMENT
            EXECUTE FUNCTION api_log_ring_mark_erasure_tx();
    END IF;
    IF to_regclass('api_logs') IS NOT NULL THEN
        CREATE OR REPLACE TRIGGER trg_api_logs_guard_ring_erasure
            AFTER DELETE ON api_logs
            FOR EACH STATEMENT
            EXECUTE FUNCTION api_log_ring_guard_erasure();
    END IF;
END
$$
"""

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
#: is in it, else ``DELETE`` of the old days. ``cutoff`` must not be after
#: today UTC (preventing an off-by-one or local-timezone date from truncating
#: live days). ``TRUNCATE`` needs the slot's three partitions to itself: it
#: checks for retained days and counts expiring rows *before* taking the lock,
#: waits for the lock at most :data:`EXPIRE_LOCK_SECONDS` without queueing
#: behind a reader (``NOWAIT``, retried), re-checks for newer days under the
#: lock, and rolls back the subtransaction to release the exclusive locks if a
#: newer day appeared before falling back to ``DELETE``. The slots of today and
#: tomorrow UTC (computed directly from the UTC date, independent of session
#: time zone and DST), which writers fill or are about to, are only ever
#: deleted from. Both live-slot and wrapped-slot fallbacks emit a ``WARNING``
#: so a misconfigured retention window (> 14 days) or stalled prune shows up in
#: logs. Call in its own short transaction and commit immediately: readers of
#: ``api_logs_full`` lock all ring partitions during planning and wait while a
#: slot's ``ACCESS EXCLUSIVE`` lock is held. ``rows`` is the number of
#: requests whose content was removed.
EXPIRE_LOCK_SECONDS = 3

EXPIRE_FUNCTION = f"""
CREATE OR REPLACE FUNCTION api_log_content_expire(cutoff date)
RETURNS TABLE (slot smallint, action text, rows bigint)
LANGUAGE plpgsql AS $fn$
#variable_conflict use_column
DECLARE
    today_utc date;
    today_slot smallint;
    tomorrow_slot smallint;
    db_oid oid;
    s smallint;
    content_part text;
    messages_part text;
    tools_part text;
    parts text;
    has_old boolean;
    has_new boolean;
    is_live_slot boolean;
    slot_busy boolean;
    any_busy boolean;
    all_locked boolean;
    failed_slot smallint;
    failed_wrapped boolean;
    deadline timestamptz;
    grace_deadline timestamptz;
    removed bigint;
    states text[] := array_fill('skip'::text, ARRAY[{SLOTS}]);
    counts bigint[] := array_fill(0::bigint, ARRAY[{SLOTS}]);
BEGIN
    IF cutoff IS NULL THEN
        RAISE EXCEPTION 'api_log_content_expire needs a cutoff day';
    END IF;
    today_utc := (clock_timestamp() AT TIME ZONE 'UTC')::date;
    IF cutoff > today_utc THEN
        RAISE EXCEPTION 'api_log_content_expire cutoff (%) cannot be after today UTC (%)',
            cutoff, today_utc;
    END IF;
    today_slot := ((((today_utc - DATE '1970-01-01') % {SLOTS}) + {SLOTS}) % {SLOTS})::smallint;
    tomorrow_slot := ((today_slot + 1) % {SLOTS})::smallint;
    SELECT oid INTO db_oid FROM pg_database WHERE datname = current_database();

    -- Phase 1: Classify every slot, pre-count TRUNCATE candidates, and finish
    -- all known DELETE slots (today/tomorrow UTC and wrapped slots) while zero
    -- ACCESS EXCLUSIVE locks are held.
    FOR i IN 0..{SLOTS - 1} LOOP
        s := i;
        has_old := EXISTS (SELECT 1 FROM {CONTENT} c WHERE c.slot = s AND c.day < cutoff)
                OR EXISTS (SELECT 1 FROM {MESSAGES} m WHERE m.slot = s AND m.day < cutoff)
                OR EXISTS (SELECT 1 FROM {TOOL_SETS} t WHERE t.slot = s AND t.day < cutoff);
        CONTINUE WHEN NOT has_old;

        is_live_slot := (s = today_slot OR s = tomorrow_slot);
        has_new := EXISTS (SELECT 1 FROM {CONTENT} c WHERE c.slot = s AND c.day >= cutoff)
                OR EXISTS (SELECT 1 FROM {MESSAGES} m WHERE m.slot = s AND m.day >= cutoff)
                OR EXISTS (SELECT 1 FROM {TOOL_SETS} t WHERE t.slot = s AND t.day >= cutoff);

        IF is_live_slot OR has_new THEN
            IF is_live_slot THEN
                RAISE WARNING
                    'api_log_content_expire: slot % is today or tomorrow UTC '
                    '(today=%, tomorrow=%); deleting rows before % instead of '
                    'truncating (keep retention at most % days)',
                    s, today_slot, tomorrow_slot, cutoff, {SLOTS - 2};
            ELSE
                RAISE WARNING
                    'api_log_content_expire: slot % also holds days on or after % '
                    '(the ring wrapped); deleting rows before % instead of truncating',
                    s, cutoff, cutoff;
            END IF;
            DELETE FROM {CONTENT} c WHERE c.slot = s AND c.day < cutoff;
            GET DIAGNOSTICS removed = ROW_COUNT;
            DELETE FROM {MESSAGES} m WHERE m.slot = s AND m.day < cutoff;
            DELETE FROM {TOOL_SETS} t WHERE t.slot = s AND t.day < cutoff;
            states[s + 1] := 'done_delete';
            counts[s + 1] := removed;
        ELSE
            content_part := format('{CONTENT}_s%s', lpad(s::text, 2, '0'));
            EXECUTE format('SELECT count(*) FROM %I WHERE day < $1', content_part)
                INTO removed USING cutoff;
            states[s + 1] := 'cand';
            counts[s + 1] := removed;
        END IF;
    END LOOP;

    -- Phase 2: Wait up to EXPIRE_LOCK_SECONDS for readers on TRUNCATE
    -- candidates to finish while holding ZERO ACCESS EXCLUSIVE locks, so view
    -- readers on today's data are never stalled behind an already-truncated
    -- slot. Any candidate still held by a reader at the deadline is deleted
    -- from here, still with zero exclusive locks held.
    IF 'cand' = ANY(states) THEN
        deadline := clock_timestamp() + interval '{EXPIRE_LOCK_SECONDS} seconds';
        LOOP
            any_busy := false;
            FOR i IN 0..{SLOTS - 1} LOOP
                CONTINUE WHEN states[i + 1] <> 'cand';
                content_part := format('{CONTENT}_s%s', lpad(i::text, 2, '0'));
                messages_part := format('{MESSAGES}_s%s', lpad(i::text, 2, '0'));
                tools_part := format('{TOOL_SETS}_s%s', lpad(i::text, 2, '0'));
                IF EXISTS (
                    SELECT 1 FROM pg_locks l
                    WHERE (l.database = db_oid OR l.database = 0)
                      AND l.pid <> pg_backend_pid()
                      AND l.relation IN (
                          to_regclass(content_part),
                          to_regclass(messages_part),
                          to_regclass(tools_part)
                      )
                ) THEN
                    any_busy := true;
                END IF;
            END LOOP;
            EXIT WHEN NOT any_busy OR clock_timestamp() >= deadline;
            PERFORM pg_sleep(0.05);
        END LOOP;

        IF any_busy THEN
            FOR i IN 0..{SLOTS - 1} LOOP
                CONTINUE WHEN states[i + 1] <> 'cand';
                s := i;
                content_part := format('{CONTENT}_s%s', lpad(s::text, 2, '0'));
                messages_part := format('{MESSAGES}_s%s', lpad(s::text, 2, '0'));
                tools_part := format('{TOOL_SETS}_s%s', lpad(s::text, 2, '0'));
                slot_busy := EXISTS (
                    SELECT 1 FROM pg_locks l
                    WHERE (l.database = db_oid OR l.database = 0)
                      AND l.pid <> pg_backend_pid()
                      AND l.relation IN (
                          to_regclass(content_part),
                          to_regclass(messages_part),
                          to_regclass(tools_part)
                      )
                );
                IF slot_busy THEN
                    DELETE FROM {CONTENT} c WHERE c.slot = s AND c.day < cutoff;
                    GET DIAGNOSTICS removed = ROW_COUNT;
                    DELETE FROM {MESSAGES} m WHERE m.slot = s AND m.day < cutoff;
                    DELETE FROM {TOOL_SETS} t WHERE t.slot = s AND t.day < cutoff;
                    states[s + 1] := 'done_delete';
                    counts[s + 1] := removed;
                END IF;
            END LOOP;
        END IF;
    END IF;

    -- Phase 3: Lock all remaining clean candidates together with NOWAIT (never
    -- sleeping or deleting while any exclusive lock is held). The subtransaction
    -- wraps ONLY locking and the wrapped-slot recheck (never mutating rows or
    -- states), so lock contention or a newly wrapped slot rolls back every
    -- exclusive lock cleanly without ever catching errors during TRUNCATE.
    -- TRUNCATE runs only after all locks are secured, outside the EXCEPTION
    -- block, so any unexpected failure propagates and rolls back the entire call
    -- instead of misreporting rolled-back slots as truncated.
    grace_deadline := clock_timestamp() + interval '0.25 seconds';
    LOOP
        EXIT WHEN NOT ('cand' = ANY(states));
        all_locked := false;
        failed_slot := -1;
        failed_wrapped := false;

        BEGIN
            FOR i IN 0..{SLOTS - 1} LOOP
                CONTINUE WHEN states[i + 1] <> 'cand';
                s := i;
                failed_slot := s;
                content_part := format('{CONTENT}_s%s', lpad(s::text, 2, '0'));
                messages_part := format('{MESSAGES}_s%s', lpad(s::text, 2, '0'));
                tools_part := format('{TOOL_SETS}_s%s', lpad(s::text, 2, '0'));
                parts := format('%I, %I, %I', content_part, messages_part, tools_part);

                EXECUTE 'LOCK TABLE ' || parts || ' IN ACCESS EXCLUSIVE MODE NOWAIT';
                has_new := EXISTS (SELECT 1 FROM {CONTENT} c WHERE c.slot = s AND c.day >= cutoff)
                        OR EXISTS (SELECT 1 FROM {MESSAGES} m WHERE m.slot = s AND m.day >= cutoff)
                        OR EXISTS (SELECT 1 FROM {TOOL_SETS} t WHERE t.slot = s AND t.day >= cutoff);
                IF has_new THEN
                    failed_wrapped := true;
                    RAISE EXCEPTION 'slot_wrapped' USING ERRCODE = 'HY001';
                END IF;
            END LOOP;
            all_locked := true;
        EXCEPTION
            WHEN lock_not_available THEN
                NULL;
            WHEN SQLSTATE 'HY001' THEN
                NULL;
        END;

        IF all_locked THEN
            FOR i IN 0..{SLOTS - 1} LOOP
                CONTINUE WHEN states[i + 1] <> 'cand';
                s := i;
                content_part := format('{CONTENT}_s%s', lpad(s::text, 2, '0'));
                messages_part := format('{MESSAGES}_s%s', lpad(s::text, 2, '0'));
                tools_part := format('{TOOL_SETS}_s%s', lpad(s::text, 2, '0'));
                parts := format('%I, %I, %I', content_part, messages_part, tools_part);
                EXECUTE 'TRUNCATE ' || parts;
                states[i + 1] := 'done_truncate';
            END LOOP;
            EXIT;
        END IF;

        IF NOT failed_wrapped AND clock_timestamp() < grace_deadline THEN
            PERFORM pg_sleep(0.02);
            CONTINUE;
        END IF;

        s := failed_slot;
        IF failed_wrapped THEN
            RAISE WARNING
                'api_log_content_expire: slot % also holds days on or after % '
                '(the ring wrapped); deleting rows before % instead of truncating',
                s, cutoff, cutoff;
        END IF;
        DELETE FROM {CONTENT} c WHERE c.slot = s AND c.day < cutoff;
        GET DIAGNOSTICS removed = ROW_COUNT;
        DELETE FROM {MESSAGES} m WHERE m.slot = s AND m.day < cutoff;
        DELETE FROM {TOOL_SETS} t WHERE t.slot = s AND t.day < cutoff;
        states[s + 1] := 'done_delete';
        counts[s + 1] := removed;
    END LOOP;

    FOR i IN 0..{SLOTS - 1} LOOP
        IF states[i + 1] = 'done_truncate' THEN
            slot := i;
            action := 'truncate';
            rows := counts[i + 1];
            RETURN NEXT;
        ELSIF states[i + 1] = 'done_delete' THEN
            slot := i;
            action := 'delete';
            rows := counts[i + 1];
            RETURN NEXT;
        END IF;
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
    ROLLUP_COVERAGE_COLUMN,
    *ERASURE_GATE_FUNCTIONS,
    ERASURE_GATE_TRIGGERS,
    VIEW,
    EXPIRE_FUNCTION,
    *COMMENTS,
)


def upgrade() -> None:
    """Add the ring's tables, its view, its functions and the concurrent partial indexes."""
    for statement in STATEMENTS:
        op.execute(statement)
    bind = op.get_bind()
    invalid = [
        name
        for name in CONCURRENT_INDEXES
        if bind.execute(sa.text(INVALID_INDEX_SQL), {"name": name}).scalar()
    ]
    # CONCURRENTLY cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        for name in invalid:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        for statement in CONCURRENT_INDEXES.values():
            op.execute(statement)


def downgrade() -> None:
    """Keep everything: earlier code never reads the ring, and the view only adds to ``api_logs``.

    ``upgrade`` adds each object only when missing, or replaces it with the same
    definition, so going back up after a downgrade still works and finds the
    content written meanwhile.
    """
