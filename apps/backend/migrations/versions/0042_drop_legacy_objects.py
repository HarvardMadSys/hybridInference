"""Drop what the schema kept only for releases that can no longer start on it.

Four groups of objects stayed after the code stopped using them, so that an
older release could still run after a rollback:

- the personal organizations of ``0015_projects``: ``organizations`` (with its
  accounting trigger), ``org_members``, ``projects.org_id`` (with its two
  unique indexes and its foreign key) and ``api_keys.org_id``. Nothing has
  written them since ``0030_legacy_orgs_unused``, which raised the floor to
  ``0018_projects_owned_by_accounts``;
- the rollback mirror of ``0014_legacy_catalog_mirror``: the
  ``legacy_catalog_mirror`` trigger on ``app_config``, its function and the
  ``route_catalog`` table it fills. No release since
  ``0012_application_documents`` reads the table;
- the withdrawn agent invitations of ``0016_agent_provisioning``:
  ``agent_invite_tokens``, ``agent_provisioned_accounts`` and
  ``api_keys.credential_scope``, unread since ``0017_revoke_scoped_keys``;
- ``agent_grants.allowed_mcp``, which no statement has named since grants
  stopped carrying MCP servers (2026-08). Only a database the service created
  before the versioned migrations has it.

This revision drops them all, makes ``projects.user_id`` ``NOT NULL`` (every
project belongs to its account) and raises the compatibility floor to
``0030_legacy_orgs_unused``: the oldest release that writes none of them and
runs on the result. Older releases refuse to start.

It refuses to run while a project has no owning account, naming the project
ids only (names are user content and end up in deploy logs), with the SQL that
assigns or deletes it. Such a project is a ``team`` project of ``0015``, which
no current code shows.

The release before this one keeps serving while it runs. Every request reads
``api_keys`` and then ``projects`` in one statement, so before any statement
needs them the revision takes its locks this way:

1. the advisory lock every write of an account's keys or quota takes first, in
   shared mode, exclusively, as ``0018`` and ``0030`` did: such a write either
   ends before the revision goes on, or waits for it before it touches a table;
2. the tables nothing reads any more, which no request waits for;
3. ``projects``, then ``api_keys``, ``app_config`` and ``agent_grants`` without
   waiting. A request that already holds ``api_keys`` and waits for
   ``projects`` would deadlock with a revision that held ``projects`` and
   waited for ``api_keys``; when one of them is not free at once, the revision
   lets go of ``projects`` and tries again, for up to :data:`LOCK_RETRY_SECONDS`.

``python -m migrations upgrade`` exits 75 when it runs out of time, as on any
lock timeout: nothing changed, run it again later.

Revision ID: 0042_drop_legacy_objects
Revises: 0041_application_accounts
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op

from migrations.compat import raise_compat_floor

revision = "0042_drop_legacy_objects"
down_revision = "0041_application_accounts"
branch_labels = None
depends_on = None
compatibility = "contract"

#: The oldest code that runs on the result: the release that stopped writing
#: the personal organizations.
FLOOR = "0030_legacy_orgs_unused"

#: Every write of an account's keys or quota takes this first, in shared mode.
LOCK_KEY_WRITERS = "SELECT pg_advisory_xact_lock(hashtextextended('hybridinference:api-keys', 0))"

#: The tables no release on the floor reads, so no request holds them.
UNREAD_TABLES = (
    "organizations",
    "org_members",
    "route_catalog",
    "agent_invite_tokens",
    "agent_provisioned_accounts",
)

#: How long the revision keeps trying for ``projects``, ``api_keys``,
#: ``app_config`` and ``agent_grants`` together before it fails as on a lock
#: timeout.
LOCK_RETRY_SECONDS = 3

LOCK_TABLES = f"""
DO $$
DECLARE
    deadline timestamptz := clock_timestamp() + interval '{LOCK_RETRY_SECONDS} seconds';
    unread text;
BEGIN
    FOREACH unread IN ARRAY ARRAY[{", ".join(f"'{table}'" for table in UNREAD_TABLES)}] LOOP
        IF to_regclass(unread) IS NOT NULL THEN
            EXECUTE format('LOCK TABLE %I IN ACCESS EXCLUSIVE MODE', unread);
        END IF;
    END LOOP;
    LOOP
        BEGIN
            LOCK TABLE projects IN ACCESS EXCLUSIVE MODE;
            LOCK TABLE api_keys IN ACCESS EXCLUSIVE MODE NOWAIT;
            LOCK TABLE app_config IN ACCESS EXCLUSIVE MODE NOWAIT;
            LOCK TABLE agent_grants IN ACCESS EXCLUSIVE MODE NOWAIT;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN
            -- The locks of this block are released here.
            IF clock_timestamp() >= deadline THEN
                RAISE;
            END IF;
        END;
        PERFORM pg_sleep(0.05);
    END LOOP;
END
$$
"""

#: A project with no owning account cannot become ``NOT NULL``. Refuse, naming
#: the ids only.
REFUSE_OWNERLESS_PROJECTS = """
DO $$
DECLARE ownerless text;
BEGIN
    SELECT string_agg(id, ', ' ORDER BY id) INTO ownerless
    FROM projects WHERE user_id IS NULL;
    IF ownerless IS NOT NULL THEN
        RAISE EXCEPTION 'projects without an owning account: %', ownerless
            USING HINT = 'Give each one its account '
                         '(UPDATE projects SET user_id = ''<user id>'' WHERE id = ''<id>'') '
                         'or delete it (DELETE FROM projects WHERE id = ''<id>''); '
                         'then run the migration again.';
    END IF;
END
$$
"""

#: The statements, in order. Dropping ``projects.org_id`` drops its two unique
#: indexes and its foreign key; dropping ``organizations`` drops its accounting
#: trigger; dropping the mirror function drops its trigger on ``app_config``.
STATEMENTS = (
    LOCK_KEY_WRITERS,
    LOCK_TABLES,
    REFUSE_OWNERLESS_PROJECTS,
    "ALTER TABLE projects ALTER COLUMN user_id SET NOT NULL",
    "ALTER TABLE projects DROP COLUMN IF EXISTS org_id",
    "ALTER TABLE api_keys DROP COLUMN IF EXISTS org_id, DROP COLUMN IF EXISTS credential_scope",
    "DROP TABLE IF EXISTS org_members",
    "DROP TABLE IF EXISTS organizations",
    "DROP TRIGGER IF EXISTS legacy_catalog_mirror ON app_config",
    "DROP FUNCTION IF EXISTS mirror_legacy_catalog()",
    "DROP TABLE IF EXISTS route_catalog",
    "DROP TABLE IF EXISTS agent_provisioned_accounts",
    "DROP TABLE IF EXISTS agent_invite_tokens",
    "ALTER TABLE agent_grants DROP COLUMN IF EXISTS allowed_mcp",
)


def upgrade() -> None:
    """Drop the objects only older releases used, and raise the floor to the oldest that runs."""
    for statement in STATEMENTS:
        op.execute(statement)
    raise_compat_floor(FLOOR, by=revision)


def downgrade() -> None:
    """Restore nothing: the dropped objects held only what older releases wrote.

    The floor never goes down, so a release that would read them refuses to
    start anyway. To go back, restore the backup taken before the upgrade.
    """
