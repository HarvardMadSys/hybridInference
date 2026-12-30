"""Record the expiry and suspension an administrator puts on an account's keys.

They were kept only on the account's unrevoked key rows, so whatever revoked
those rows lifted them: the owner's own revoke or archived project, an
organization's removal and restore of a member. The next key was then free of
both.

- ``account_key_terms`` holds them per account. It is a table of its own, not
  columns of ``account_quotas``: a row there means the account's quota is the
  one it records, so one written for an expiry alone would lift a monthly quota
  that only the keys carry. A row leaves with its account.
- The ``record_account_key_terms`` trigger writes it whenever a key that is not
  revoked is suspended or given an expiry, whichever release does it: the
  suspension stands once one key has it, and the soonest expiry wins. Resuming
  a key leaves the suspension only if another still holds it.
- ``refresh_account_key_expiry`` handles an administrator explicitly extending
  or clearing the expiry, even when the previous release writes the same value
  the key already has. The account's record can be earlier than every live key.
  Neither rotating nor revoking a key lifts that record.
- The accounts restricted now are read from their unrevoked keys. A revoked key
  says nothing: its expiry may have been lifted, or replaced, before.

The triggers are created before the keys are read, and the lock on ``api_keys``
keeps writers out until the revision commits, so no restriction set meanwhile
is missed. They fire for ``status`` and ``expires_at`` only, never for the
``last_used_at`` a request writes.

Expand only: a table earlier releases never read. While one runs beside this
release or after a rollback, its own rule still applies to the keys it makes,
and a release of the keys by revoking them there (``DELETE
/admin/api-keys/{user_id}``) stays recorded until it is repeated here.

Revision ID: 0051_account_key_terms
Revises: 0050_application_account_links
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op

revision = "0051_account_key_terms"
down_revision = "0050_application_account_links"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS account_key_terms ("
    "user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, "
    "suspended BOOLEAN NOT NULL DEFAULT FALSE, "
    "expires_at TIMESTAMPTZ, "
    "updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
    ")",
    # An id without an account, which an administrator may mint a key for, has
    # no owner to lift anything and gets no row.
    """CREATE OR REPLACE FUNCTION record_account_key_terms() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.status = 'revoked' THEN
            RETURN NULL;
        END IF;
        IF TG_OP = 'UPDATE' AND OLD.status = 'suspended' AND NEW.status <> 'suspended' THEN
            UPDATE account_key_terms SET updated_at = NOW(), suspended = EXISTS (
                SELECT 1 FROM api_keys
                WHERE user_id = NEW.user_id AND status = 'suspended')
            WHERE user_id = NEW.user_id;
        END IF;
        IF NEW.status = 'suspended' OR NEW.expires_at IS NOT NULL THEN
            INSERT INTO account_key_terms AS t (user_id, suspended, expires_at)
            SELECT id, NEW.status = 'suspended', NEW.expires_at
            FROM users WHERE id = NEW.user_id
            ON CONFLICT (user_id) DO UPDATE SET
                suspended = t.suspended OR EXCLUDED.suspended,
                expires_at = LEAST(t.expires_at, EXCLUDED.expires_at),
                updated_at = NOW();
        END IF;
        RETURN NULL;
    END $$""",
    "CREATE OR REPLACE TRIGGER record_account_key_terms "
    "AFTER INSERT OR UPDATE OF status, expires_at ON api_keys "
    "FOR EACH ROW EXECUTE FUNCTION record_account_key_terms()",
    # UPDATE OF distinguishes SET expires_at = NULL on a NULL row from a
    # status-only update. Rotation also names expires_at, but changes key_hash:
    # it may tighten the record above, never replace it with a later expiry.
    """CREATE OR REPLACE FUNCTION refresh_account_key_expiry() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE account_key_terms AS t SET updated_at = NOW(), expires_at = (
            SELECT MIN(k.expires_at) FROM api_keys AS k
            WHERE k.user_id = NEW.user_id AND k.status <> 'revoked')
        WHERE t.user_id = NEW.user_id AND t.expires_at IS NOT NULL
          AND (NEW.expires_at IS NULL OR NEW.expires_at > t.expires_at);
        RETURN NULL;
    END $$""",
    "CREATE OR REPLACE TRIGGER refresh_account_key_expiry "
    "AFTER UPDATE OF expires_at ON api_keys FOR EACH ROW "
    "WHEN (OLD.status <> 'revoked' AND NEW.status <> 'revoked' "
    "AND OLD.user_id = NEW.user_id AND OLD.key_hash = NEW.key_hash) "
    "EXECUTE FUNCTION refresh_account_key_expiry()",
    "INSERT INTO account_key_terms (user_id, suspended, expires_at) "
    "SELECT k.user_id, bool_or(k.status = 'suspended'), MIN(k.expires_at) "
    "FROM api_keys k JOIN users u ON u.id = k.user_id "
    "WHERE k.status <> 'revoked' AND (k.status = 'suspended' OR k.expires_at IS NOT NULL) "
    "GROUP BY k.user_id ON CONFLICT (user_id) DO NOTHING",
)


def upgrade() -> None:
    """Add the table and its triggers, and record the restrictions in force."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the table and its triggers: earlier code never reads the table."""
