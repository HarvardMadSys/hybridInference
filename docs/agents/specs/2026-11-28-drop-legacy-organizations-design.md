# Drop the organizations of revision 0015

Status: accepted; both releases are implemented, release 1 as `0030_legacy_orgs_unused` and release 2 as `0033_drop_legacy_orgs`. The first contract revisions of this repository, as
[versioned schema migrations](2026-11-02-versioned-schema-migrations-design.zh.md)
§5.1 describes them: a release stops using the objects, a later one drops them.

## Context

`0015_projects` put a hidden personal organization between an account and its
projects: `organizations`, `org_members`, `projects.org_id` and
`api_keys.org_id`. `0018_projects_owned_by_accounts` moved the ownership of
projects and the account quota to the account. It added three triggers so that
a release from before it keeps working: `projects_adopt_legacy_owner`,
`account_quotas_mirror_to_organization` and `organizations_carry_legacy_writes`.
`0022_ledger_currency` gave `organizations` native budget columns and an
accounting trigger. The organizations of `0029_orgs` (`orgs`,
`org_sso_connections`, `org_memberships`) are a separate model and are not
touched here.

Since `0018`, the service reads none of the old objects. It still writes them,
for a release from before `0018` after a rollback:

- `ensure_legacy_org` creates the organization `org_p_<user id>` and its owner
  row before a project or a Default project is made;
- a new project and a new key carry that id in `org_id`;
- the startup backfill revisits an account whose key has no `org_id`;
- a hard delete removes the placeholder organization, because the first
  projects release named it after the account (`user_name`).

Two more things depend on the old objects. The unique indexes on
`projects (org_id, lower(name))` and `projects (org_id) WHERE is_default` keep
an account's active project names unique, and the 409 of the projects API
recognizes the first by name. The accounting schema lists `organizations`, so
the gateway refuses to start without its budget columns and trigger.

No revision has raised the compatibility floor yet. It is unset, or at
`0022_ledger_currency` on a database whose ledger currency the offline migration
(`ops/accounting_currency.py --apply`) changed. With it unset, any older release,
also one from before `0018`, may start on the database.

The maintainer asked for the contract after #1840: a release that stops the
writes, then a revision that drops the objects and raises the floor.

## What changes

### Release 1 (first pull request)

Revision `0030_legacy_orgs_unused`, a **contract** that raises the floor to
`0018_projects_owned_by_accounts`; a floor already higher (`0022_ledger_currency`)
stays, because the floor only rises. Every release since `0018` keeps working on
its result; releases before it refuse to start, as they must, because release 1
no longer writes what they read. In one transaction, after taking its locks
(see "Locks" below):

1. gives an owning account to each project that still has none but a personal
   placeholder organization (the adoption the startup backfill does today);
2. refuses to run while an account has two active projects with one name (any
   case) or two Default projects, naming the project ids only;
3. makes `projects.org_id` nullable;
4. creates the unique indexes `idx_projects_user_name` on
   `projects (user_id, lower(name)) WHERE status = 'active'` and
   `idx_projects_user_default` on `projects (user_id) WHERE is_default`;
5. drops the three `0018` triggers and their functions. Each one only served a
   release from before `0018`. The accounting trigger of `organizations` stays:
   the startup check of release 0 requires it, and release 0 still inserts
   placeholders.

#### Locks

The release before serves while `0030` runs, so the revision must neither
deadlock with it nor block it for long. It first takes the advisory lock every
key and quota writer takes in shared mode (`0018`'s `LOCK_QUOTA_WRITERS`), in
exclusive mode, then `organizations` and `projects`. Two lookups of the
release before read `projects` and `account_quotas` in one statement, in
opposite orders (a key's auth context, and the session quota), so no single
order for those two is safe: the revision takes `account_quotas` with `NOWAIT`,
and when it is busy, rolls back to a savepoint, releasing `projects`, and tries
again for up to 3 s. Each single wait is at most 3 s (the migration's lock
timeout); a run can last about 9 s in the worst case, and hold the advisory lock,
which blocks key and quota writes, for about 6 s. `python -m migrations upgrade`
exits 75 on a deadlock (40P01) as on a lock timeout: nothing changed, run it
again later.

The service then:

- writes no row to `organizations` or `org_members`, and leaves `org_id` NULL on
  a new project and a new key. `ensure_legacy_org` and `legacy_org_id` go;
- runs the startup backfill on accounts without a Default project and on keys
  without a project, without reading `org_id`, and without the adoption the
  revision did;
- still deletes the placeholder organization on a hard delete, but only when the
  table exists (`to_regclass`, as `reset_password.py` does for
  `org_memberships`), in a savepoint that ignores a table dropped in the
  meantime by `0033`. The erasure stays complete, and the code runs on the
  schema of release 2;
- answers 409 for a duplicate name from either index (`idx_projects_org_name` for
  a project release 0 wrote, `idx_projects_user_name` for any);
- names the columns of its project queries (no `SELECT *`), so a cached plan
  does not fail when release 2 drops `projects.org_id` while it serves;
- leaves `organizations` out of the accounting schema lists (`AMOUNT_COLUMNS`,
  `ACCOUNTING_TRIGGERS`): the startup check stops requiring it, and the offline
  currency migration stops converting it. With the bridge triggers gone, nothing
  updates those rows, so an unconverted row raises nothing;
- drops the unused `org_id` parameter of `increment_user_cost_amount` from the
  three stores. The base store's `increment_user_costs` passed
  `increment.org_id`, a field `CostIncrement` does not have.

`make deploy` and `make rollback` refuse to start a backend image without the
label `org.hybridinference.schema.migrations=alembic` on a database whose floor
is set. Such an image predates versioned migrations, ignores the floor and
creates its own tables at start. The migration rules ask for this check before
the first contract. `gateway_ops.py` has no database connection of its own: it
reads the label with `docker image inspect`, and the floor with
`python -m migrations status` in a one-off container of the image that ran the
migrations. When it cannot read the floor, it refuses. A labelled image is asked
itself: `migrations status` in that image must exit 0, so an image older than the
floor is refused before it is started. An image not present on the host is
reported as such.

For an account owner nothing changes: the same projects, keys, quotas, and a 409
on a duplicate name.

### Release 2 (second pull request, after a release with the first)

Revision `0033_drop_legacy_orgs`, a contract that raises the floor to
`0030_legacy_orgs_unused`. After taking its locks (see "Release 2 as
implemented" below), it:

1. refuses to run while a project has no owning account, naming the project ids,
   with the SQL that assigns or deletes it;
2. makes `projects.user_id` `NOT NULL`;
3. drops `projects.org_id` (with its two indexes and its foreign key),
   `api_keys.org_id`, `org_members` and `organizations` (with its accounting
   trigger).

The code drops the guarded delete and the old index name. The release notes mark
the release as breaking: a backend older than release 1 refuses to start once
the revision ran, so the oldest release to roll back to is release 1.

#### Release 2 as implemented

The drops need `ACCESS EXCLUSIVE` on `users` as well as on `api_keys`,
`projects`, `org_members` and `organizations`: dropping `org_members` drops its
foreign key to `users`, and PostgreSQL drops the key's triggers on `users`
under that lock. Release 1 takes these tables in opposite orders. The lookups
of a request read `api_keys`, `users` and `projects`, in that order. A sign-up
writes `users`, `projects` and then `api_keys`. A service account holds all
three when it takes the advisory lock of the key writers. So no fixed order of
waits is safe, and the advisory lock first, as `0030` takes it, would deadlock
with a service account's creation.

The revision waits for one lock only, `api_keys`, while it holds no other: the
lookups take `api_keys` first, so they queue behind it and hold nothing else.
Then it takes `users`, `projects`, `org_members` and `organizations`, in this
order, with `NOWAIT`. When one is busy, it rolls back to its savepoint, which
releases `api_keys` too, and tries again 50 ms later, for 3 s. It takes no
advisory lock. A revision that never waits while it holds a lock cannot be in a
deadlock. In the worst case a run gives up after about 6 s and exits 75,
having changed nothing. Requests wait for it at most 3 s at a time. The
refusal of ownerless projects runs after the locks and before the first change.

The migration tests show each order of release 1 against the revision: a
request's key and quota lookups, a key creation, a sign-up, a service account,
a hard delete, and a table held past 3 s while requests go on. The fixed order
of waits deadlocks with the sign-up and the hard delete, and the advisory lock
first deadlocks with the service account; the tests fail on both.

## Not included

- The organizations of `0029_orgs`. They keep their names.
- Projects of a `team` organization from `0015` have no owning account and are
  shown by no current code. Release 2 refuses to run while one exists, rather
  than delete it.
- A check that stops an operator from skipping release 1. See "Rollout and
  undo".

## Decisions

| Decision | Why | The other way |
|---|---|---|
| `0030` is a contract with the floor at `0018`. | Release 1 stops the writes that a release from before `0018` reads. With the floor unset, such a release may still start, and its startup backfill moves every key whose `org_id` is NULL into Default. Every release since `0018` keeps working. | An `expand` marker, as the maintainer first described: it leaves releases before `0018` free to start on data they misread. |
| The unique indexes on `user_id` come in `0030`. | A contract may narrow. On existing data they refuse what the `org_id` indexes refuse. With them, release 1 needs no name check of its own, and no duplicate can appear between the releases. | A check in code under a lock: more code, and release 0 after a rollback could still write duplicates. |
| `0030` drops the `0018` triggers. | They only served releases before `0018`, which the floor now refuses. Dropped, they no longer update placeholder rows, which the offline currency migration of release 1 no longer converts and which would then fail the currency check. | Keep them until release 2: then release 1 must keep converting `organizations`. |
| A guarded delete on hard delete in release 1. | Erasure stays complete, and the statement is skipped on the schema of release 2. | No delete, as first asked: an erased account's placeholder, with the name the first release gave it, stays until release 2. Renaming them in the revision would still leave a row per erased account. |
| Two pull requests. The second merges only after a release with the first is published. | Releases are cut from `dev` several times a day. If both land between two releases, no release can serve during the migration of the other. | One pull request. |
| Refuse bad data, never fix it silently. | A duplicate or an ownerless project is user data. `0018` refuses the same way. The refusals name ids only, because names are user content and end up in deploy logs. | Rename or delete: changes data nobody approved. |
| The deploy check is in this pull request. | `0030` is the first contract, and the migration rules ask for the check before it. `make deploy` already refuses an image without migrations at the migration step; the restore after a failed deploy and `make rollback` start an older image without migrating, so they check the label. | A separate pull request first: one more release in the sequence. |

## Acceptance criteria

Release 1 (the first pull request):

1. Creating an account (password, first administrator, service account, phone
   and SSO), a key, a project and a Default project writes no row to
   `organizations` or `org_members`, and leaves `org_id` NULL on the project and
   the key. Shown by database tests; repeatable by hand with `psql` on a local
   deployment.
2. A second active project with the same name (any case) for the same account is
   refused with 409 on create and on rename, also when the existing project has
   an `org_id`. Another account may use the name. Shown by database and API
   tests. For a duplicate between two projects that both have an `org_id`,
   PostgreSQL names `idx_projects_org_name`, the older index, so release 0 keeps
   its 409; a migration test shows the name it reports.
3. The service runs on a database where the drops of release 2 were applied:
   the startup checks pass, and sign-up, key and project creation, rename, the
   Default project, the startup backfill, cost recording and a hard delete work.
   Shown by a database test that applies the drops to its own database. This is
   what makes release 1 an honest floor for release 2.
4. `0030` on a database at `0029_orgs` with placeholder organizations and
   projects: afterwards the floor is `0018_projects_owned_by_accounts` (and stays
   `0022_ledger_currency` where it was that),
   `projects.org_id` accepts NULL, the new indexes exist, the `0018` triggers are
   gone, and an ownerless personal project has its account. The statements of
   release 0 (`ensure_legacy_org`, a project and a key with `org_id`, a quota
   write) still succeed. With a duplicate name it refuses, names the ids, and
   changes nothing. Shown by a migration test.
5. A backend whose chain lacks `0018` refuses to start on the result; release 0's
   chain starts. Shown by `require_schema` tests.
6. `make rollback`, and the restore after a failed deploy, refuse an image
   without the migrations label when the floor is set, and go ahead otherwise.
   Shown by unit tests of `gateway_ops`.
7. The migration rules accept `0030` as a contract. Shown by
   `test_migration_hygiene.py`.
8. A local deployment upgraded from the current release starts, and a project
   and a key can be made through the console. Shown by hand on a local
   deployment with a database, the gateway and the console run from source:
   the example deployment runs without a database. The migration runs while the
   current release still serves; afterwards the current release starts again on
   the result. `make deploy` and `make rollback` are covered by the unit tests of
   criterion 6, not by this check.
9. `make test`, `make test-db-local` and `make docs-verify` pass.

Release 2 (the second pull request), repeated in its own section when it opens:

10. The contract runs on a database at the revision before it
    (`0032_stats_retained_country`), raises the floor to `0030`, and leaves none
    of the dropped objects. A backend whose chain lacks `0030`
    refuses to start. Shown by migration and `require_schema` tests.
11. With an ownerless project, the revision refuses before it changes anything
    and names it. Shown by a migration test.
12. The tests of criterion 3 run on the real revision, not on a copy of its
    statements.

## Docs and tests that change

- `docs/developer/database.md` (the accounts row) and its zh_CN catalog;
  `docs/developer/accounting.md` (the bridge functions); `releases.md` for
  release 2 (the oldest release to roll back to); the docstrings of
  `project_backfill.py`, `projects.py` and `accounting_schema.py`.
- The migration tests of `0018` and `0022` that upgrade to head and then write
  `organizations` pin their revision (`0029_orgs`). The hard-delete test of
  `test_projects_postgres.py` follows the guarded delete.

## Rollout and undo

- Release 1: an ordinary deploy. To undo, deploy release 0 again: it starts on
  the floor `0018`, and without the triggers nothing reads the copies they kept.
  Among its own projects the new indexes refuse what the `org_id` indexes
  refuse. A name that a project of release 1 already has is refused too: on
  create, release 0 compares the names itself first and answers 409; on a rename
  or a race of two creates the index refuses, and release 0, which does not know
  the new index, answers 500 instead of 409.
  Its startup backfill fills `org_id` on the keys release 1 made. A release from
  before `0018` refuses to start, by design.
- Release 2: take a backup first, as for every release. The dropped objects hold
  only placeholders and copies of `account_quotas`. To undo, restore the backup.
- An operator who skips release 1 runs both revisions in one upgrade while
  release 0 serves: until the switch, release 0 fails every write that touches
  the dropped objects (sign-up on all paths, key and project creation, hard
  delete), and a rollback to it is refused at start. The release notes of release 2 name
  release 1 as the release to upgrade through, and as the oldest to roll back
  to.
