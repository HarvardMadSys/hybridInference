"""Stop needing the personal organizations of ``0015_projects``.

``0015_projects`` put a hidden personal organization (``org_p_<user id>``)
between an account and its projects; ``0018_projects_owned_by_accounts`` gave
projects and the account quota to the account, and three triggers kept the old
copies in step for a release from before it. The release with this revision
writes no organization, no membership and no ``org_id`` any more, so a release
from before ``0018`` would misread its data. This revision raises the
compatibility floor to ``0018`` (a floor already higher stays) and, in one
transaction:

- gives an owning account to each project that still has none but a personal
  organization (what the startup backfill did until this release);
- refuses to run while an account has two active projects with one name, in
  any case, or two Default projects, naming the project ids;
- makes ``projects.org_id`` nullable;
- keeps an account's active project names, and its Default project, unique
  with indexes on ``projects.user_id``: on existing data they refuse what the
  indexes on ``org_id`` refuse;
- drops the three triggers ``0018`` added, and their functions. Each served
  only a release from before ``0018``.

``organizations``, ``org_members``, both ``org_id`` columns, their indexes and
the accounting trigger of ``organizations`` stay: the release before this one
still writes them and its startup check requires that trigger. A later
contract revision drops them.

The release before this one keeps serving while this runs. A transaction that
holds a lock the revision waits for, and then waits for a lock the revision
holds, deadlocks with it; PostgreSQL ends one of the two after a second, the
one that waited first, which is often a request. So before any statement
needs them, the revision takes its locks this way:

1. the advisory lock that every write of an account's keys or quota takes
   first, in shared mode (``_lock_account_keys`` and ``_lock_all_account_keys``
   in ``serving.storage.postgres_operational``), exclusively, as ``0018`` did.
   Such a write either ends before the revision goes on, or waits for it
   before it touches a table. Key creation is one: it reads
   ``account_quotas`` before ``projects``;
2. ``organizations``. That release writes it when it creates an account or a
   project, before the project, and deletes from it in a hard delete, under
   the advisory lock; no lookup reads it;
3. ``projects``, then ``account_quotas`` without waiting. Two lookups of that
   release read both in one statement, in opposite orders: the key lookup of
   every request reads ``projects`` first, the quota lookup of a session
   ``account_quotas`` first. A revision that waited for either table while it
   held the other would deadlock with one of them. When ``account_quotas`` is
   not free at once, the revision lets go of ``projects`` and tries again, for
   as long as a statement may wait for a lock.

No single wait lasts more than 3 s (the run's ``lock_timeout``), but they add
up: first the advisory lock; then ``organizations`` and the retries share 3 s
(:data:`LOCK_RETRY_SECONDS`), and the last retry may start a wait for
``projects`` just before that time is up. So a run can last about 9 s before it
gives up, and hold the advisory lock for about 6 s of it, while every write of
a key or a quota waits.

Each lock is the strongest any later statement needs (altering a column and
dropping a trigger need ``ACCESS EXCLUSIVE``). One write of that release takes
the advisory lock late: creating a service account writes its organization
and Default project first. If one runs at that moment, the two deadlock and the
revision, which waited first, is ended: ``python -m migrations upgrade`` exits
75, and the run can be repeated.

Revision ID: 0030_legacy_orgs_unused
Revises: 0029_orgs
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op

from migrations.compat import raise_compat_floor

revision = "0030_legacy_orgs_unused"
down_revision = "0029_orgs"
branch_labels = None
depends_on = None
compatibility = "contract"

#: The oldest code that runs on the result: the release that stopped reading
#: the organizations.
FLOOR = "0018_projects_owned_by_accounts"

#: Every write of an account's keys or quota takes this first, in shared mode.
LOCK_KEY_WRITERS = "SELECT pg_advisory_xact_lock(hashtextextended('hybridinference:api-keys', 0))"

#: The tables, in the order the module docstring gives. The wait for
#: ``projects`` is bounded by the run's ``lock_timeout``; the retries by
#: :data:`LOCK_RETRY_SECONDS`, after which the run fails as on a lock timeout.
LOCK_RETRY_SECONDS = 3
LOCK_TABLES = f"""
DO $$
DECLARE deadline timestamptz := clock_timestamp() + interval '{LOCK_RETRY_SECONDS} seconds';
BEGIN
    LOCK TABLE organizations IN ACCESS EXCLUSIVE MODE;
    LOOP
        BEGIN
            LOCK TABLE projects IN ACCESS EXCLUSIVE MODE;
            LOCK TABLE account_quotas IN ACCESS EXCLUSIVE MODE NOWAIT;
            RETURN;
        EXCEPTION WHEN lock_not_available THEN
            -- Both locks of this block are released here.
            IF clock_timestamp() >= deadline THEN
                RAISE;
            END IF;
        END;
        PERFORM pg_sleep(0.05);
    END LOOP;
END
$$
"""

#: A project the release before ``0018`` created while that revision ran
#: carries only its personal organization.
ADOPT_OWNERLESS_PROJECTS = (
    "UPDATE projects p SET user_id = u.id FROM users u "
    "WHERE p.user_id IS NULL AND p.org_id = 'org_p_' || u.id"
)

#: Refuse what the unique indexes below would refuse. Ids only: names are
#: user content and end up in deploy logs.
REFUSE_DUPLICATES = """
DO $$
DECLARE duplicates text;
BEGIN
    SELECT string_agg(found.ids, '; ' ORDER BY found.ids) INTO duplicates
    FROM (
        SELECT 'one name: ' || string_agg(id, ', ' ORDER BY id) AS ids
        FROM projects
        WHERE user_id IS NOT NULL AND status = 'active'
        GROUP BY user_id, lower(name)
        HAVING count(*) > 1
        UNION ALL
        SELECT 'two Default projects: ' || string_agg(id, ', ' ORDER BY id)
        FROM projects
        WHERE user_id IS NOT NULL AND is_default
        GROUP BY user_id
        HAVING count(*) > 1
    ) found;
    IF duplicates IS NOT NULL THEN
        RAISE EXCEPTION 'accounts with projects their names no longer tell apart: %', duplicates
            USING HINT = 'Give each active project of an account its own name '
                         '(UPDATE projects SET name = ''<new name>'' WHERE id = ''<id>''), '
                         'and keep one Default project per account '
                         '(UPDATE projects SET is_default = FALSE WHERE id = ''<id>''); '
                         'then run the migration again.';
    END IF;
END
$$
"""

#: The statements, in order.
STATEMENTS = (
    LOCK_KEY_WRITERS,
    LOCK_TABLES,
    ADOPT_OWNERLESS_PROJECTS,
    REFUSE_DUPLICATES,
    "ALTER TABLE projects ALTER COLUMN org_id DROP NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_user_name "
    "ON projects (user_id, lower(name)) WHERE status = 'active'",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_projects_user_default "
    "ON projects (user_id) WHERE is_default",
    "DROP TRIGGER IF EXISTS projects_adopt_legacy_owner ON projects",
    "DROP FUNCTION IF EXISTS projects_adopt_legacy_owner()",
    "DROP TRIGGER IF EXISTS account_quotas_mirror_to_organization ON account_quotas",
    "DROP FUNCTION IF EXISTS account_quotas_mirror_to_organization()",
    "DROP TRIGGER IF EXISTS organizations_carry_legacy_writes ON organizations",
    "DROP FUNCTION IF EXISTS organizations_carry_legacy_writes()",
)


def upgrade() -> None:
    """Give the account the last word on its projects, and drop the bridges to older code."""
    for statement in STATEMENTS:
        op.execute(statement)
    raise_compat_floor(FLOOR, by=revision)


def downgrade() -> None:
    """Keep everything.

    The release before this one runs on the result: it writes ``org_id`` itself,
    and among its own projects the new indexes refuse what its indexes refuse.
    The dropped triggers served only releases from before ``0018``, which the
    floor refuses; the floor never goes down.
    """
