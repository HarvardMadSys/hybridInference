"""Record which custom providers serve without an API key.

A custom provider can be a server that takes no key: a vLLM or SGLang engine
started without ``--api-key``, or Ollama. Its routes then send no
``Authorization`` header. Whether a provider is such a server is the
administrator's choice, made when they create it without a key; it is never
inferred from a provider that happens to have no key rows now, which is also
what a provider whose last key was deleted, or a backup restored without its
secrets, looks like.

- ``provider_definitions.serves_without_key`` records that choice. It is
  ``FALSE`` for every existing row: each was created with a key, so each
  still needs one.
- The ``provider_key_added`` trigger clears it whenever a key row is added for
  the provider, in the same transaction, whichever release adds the row. A
  provider given a key needs one from then on, like any other: deleting or
  disabling its keys stops its routes.

The trigger's ``UPDATE`` matches the provider's row whatever its mark, so it
always takes the row lock. A transaction still marking the row (a
configuration restore, which marks a provider only after checking that it has
no key row) holds that lock: the key insert waits for it to commit, then reads
the row again and clears the mark. Matching only a row already marked would let
the insert pass the row it sees unmarked, and both would commit, leaving a
marked provider beside a key row.

Expand only. Earlier releases name their columns, so they never read the new
one, and a row they insert gets its default. Their key inserts fire the
trigger too, so a key added during a rollback still clears the flag.

Revision ID: 0043_keyless_providers
Revises: 0042_drop_legacy_objects
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op

revision = "0043_keyless_providers"
down_revision = "0042_drop_legacy_objects"
branch_labels = None
depends_on = None
compatibility = "expand"


#: The revision's statements, in order; each can run again.
STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE provider_definitions "
    "ADD COLUMN IF NOT EXISTS serves_without_key BOOLEAN NOT NULL DEFAULT FALSE",
    """CREATE OR REPLACE FUNCTION provider_key_added() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE provider_definitions SET serves_without_key = FALSE
        WHERE provider = NEW.provider;
        RETURN NULL;
    END $$""",
    """DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'provider_key_added'
                   AND tgrelid = 'provider_api_keys'::regclass) THEN
        CREATE TRIGGER provider_key_added AFTER INSERT ON provider_api_keys
        FOR EACH ROW EXECUTE FUNCTION provider_key_added();
    END IF; END $$""",
)


def upgrade() -> None:
    """Add the column and the trigger that clears it."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Keep the column and the trigger: earlier code never reads the one, and the other only clears it.

    ``upgrade`` adds both only when missing, so going back up after a
    downgrade still works.
    """
