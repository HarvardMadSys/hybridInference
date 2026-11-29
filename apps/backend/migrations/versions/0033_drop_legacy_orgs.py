"""Drop the personal organizations of ``0015_projects``.

``0030_legacy_orgs_unused`` came with the release that stopped writing and
reading ``organizations``, ``org_members``, ``projects.org_id`` and
``api_keys.org_id``. This revision drops them and raises the compatibility
floor to ``0030``: a release from before it still writes them, and refuses to
start on the result. In one transaction, after taking its locks (below), it:

- refuses to run while a project has no owning account, naming the project
  ids, before it changes anything. Such a project belongs to a ``team``
  organization of ``0015`` and no current code shows it; the operator gives it
  an account or deletes it;
- makes ``projects.user_id`` ``NOT NULL``;
- drops ``projects.org_id``, with its foreign key and the two unique indexes on
  it, and ``api_keys.org_id``;
- drops ``org_members``, then ``organizations`` with its accounting trigger.

The release before this one keeps serving while this runs. The changes need
``ACCESS EXCLUSIVE`` on five tables: ``projects`` and ``api_keys`` for the
column drops, ``org_members`` and ``organizations`` for the table drops, and
``users``, because dropping ``org_members`` drops its foreign key to ``users``
(PostgreSQL drops the key's triggers on ``users`` under that lock). That
release takes these tables in several orders, among them:

- the key lookup of every request, and the quota lookup of a session, read
  ``api_keys``, ``users`` and ``projects`` in one statement, in that order;
- a sign-up, on every path, writes ``users``, then the Default project in
  ``projects``, then attaches the keys in ``api_keys``. A service account then
  takes the advisory lock of the key writers (``_lock_account_keys``) and
  creates its key;
- a key creation takes that advisory lock, reads the account's status in
  ``users``, reads ``projects`` and writes ``api_keys``; a key the account
  makes itself counts its keys in ``api_keys`` before it reads ``projects``, a
  key an administrator makes does not, so it takes ``projects`` before
  ``api_keys``;
- a hard delete takes the advisory lock, locks the account's row in ``users``,
  deletes from ``projects``, ``organizations`` (where the table exists) and
  ``api_keys``, and last from ``users``, which reaches ``org_members``;
- a deletion or a suspension takes the advisory lock, then writes ``users`` and
  ``api_keys``.

``users`` and ``api_keys``, and ``projects`` and ``api_keys``, are so taken in
both orders, and a service account holds ``users``, ``projects`` and
``api_keys`` when it asks for the advisory lock. A revision that waited for one
of these while it held another, or while it held the advisory lock as ``0030``
does, would deadlock with one of those transactions. So the revision takes no
advisory lock, and waits for one table lock only, while it holds none of the
others:

1. ``api_keys``. The lookups of every request take it first, so a lookup that
   comes while the revision waits queues behind it and holds nothing else;
2. then ``users``, ``projects``, ``org_members`` and ``organizations``
   (``projects`` before ``organizations``, as the hard delete takes them),
   without waiting. When one is not free at once, the revision rolls back to
   its savepoint, which releases ``api_keys`` too, and tries again 50 ms later,
   for as long as a statement may wait for a lock.

A revision that never waits while it holds a lock cannot be part of a deadlock,
whatever the order of the other transactions. No wait lasts more than 3 s (the
run's ``lock_timeout``), but the last try may start a wait for ``api_keys``
just before the 3 s of retries (:data:`LOCK_RETRY_SECONDS`) are up, so a run
can last about 6 s before it gives up: ``python -m migrations upgrade`` then
exits 75, nothing changed, and the run can be repeated. ``NOWAIT`` does not
cancel an autovacuum, so an autovacuum of ``users`` or ``projects`` that runs
past 3 s makes every try fail. Requests wait for the
revision only while it waits for ``api_keys``, at most 3 s at a time. Once it
holds every lock, the statements below take milliseconds: one scan of
``projects`` checks ``NOT NULL``.

After the commit, the release before this one runs on the result: it names the
columns of its project queries, so a statement it prepared before still
returns the same columns; its hard delete skips ``organizations`` once the
table is gone, in a savepoint of its own; and its 409 recognizes
``idx_projects_user_name``.

Revision ID: 0033_drop_legacy_orgs
Revises: 0032_stats_retained_country
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op

from migrations.compat import raise_compat_floor

revision = "0033_drop_legacy_orgs"
down_revision = "0032_stats_retained_country"
branch_labels = None
depends_on = None
compatibility = "contract"

#: The oldest code that runs on the result: the release that stopped writing
#: the organizations.
FLOOR = "0030_legacy_orgs_unused"

#: The locks, in the order the module docstring gives. The wait for
#: ``api_keys`` is bounded by the run's ``lock_timeout``; the retries by
#: :data:`LOCK_RETRY_SECONDS`, after which the run fails as on a lock timeout.
#: It must match ``DDL_LOCK_WAIT`` in ``migrations/env.py``, the run's
#: ``lock_timeout``: a revision cannot import it, as loading ``env.py`` runs
#: the migrations.
LOCK_RETRY_SECONDS = 3
LOCK_TABLES = f"""
DO $$
DECLARE deadline timestamptz := clock_timestamp() + interval '{LOCK_RETRY_SECONDS} seconds';
BEGIN
    LOOP
        BEGIN
            LOCK TABLE api_keys IN ACCESS EXCLUSIVE MODE;
            LOCK TABLE users, projects, org_members, organizations
                IN ACCESS EXCLUSIVE MODE NOWAIT;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN
            -- Every lock of this block is released here.
            IF clock_timestamp() >= deadline THEN
                RAISE;
            END IF;
        END;
        PERFORM pg_sleep(0.05);
    END LOOP;
END
$$
"""

#: Refuse what ``NOT NULL`` would refuse, before anything changes. Ids only:
#: names are user content and end up in deploy logs.
REFUSE_OWNERLESS_PROJECTS = """
DO $$
DECLARE ownerless text;
BEGIN
    SELECT string_agg(id, ', ' ORDER BY id) INTO ownerless FROM projects WHERE user_id IS NULL;
    IF ownerless IS NOT NULL THEN
        RAISE EXCEPTION 'projects without an owning account: %', ownerless
            USING HINT = 'Give each project its account '
                         '(UPDATE projects SET user_id = ''<account id>'' WHERE id = ''<id>'') '
                         'or delete it (DELETE FROM projects WHERE id = ''<id>''); '
                         'then run the migration again.';
    END IF;
END
$$
"""

#: The statements, in order.
STATEMENTS = (
    LOCK_TABLES,
    REFUSE_OWNERLESS_PROJECTS,
    "ALTER TABLE projects ALTER COLUMN user_id SET NOT NULL",
    "ALTER TABLE projects DROP COLUMN org_id",
    "ALTER TABLE api_keys DROP COLUMN org_id",
    "DROP TABLE org_members",
    "DROP TABLE organizations",
)


def upgrade() -> None:
    """Drop the personal organizations and the columns that named them."""
    for statement in STATEMENTS:
        op.execute(statement)
    raise_compat_floor(FLOOR, by=revision)


def downgrade() -> None:
    """Keep everything.

    The release before this one runs on the result and reads none of what this
    dropped. Recreating the objects would bring back empty tables and NULL
    columns, which a release from before ``0030`` would misread, and which the
    floor refuses anyway; the floor never goes down. The dropped rows were only
    placeholders and copies of ``account_quotas``: to get them back, restore
    the backup taken before the upgrade.
    """
