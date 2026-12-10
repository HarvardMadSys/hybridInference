"""PostgresOperationalStore: the audit rows its own transactions write.

Bootstrap, soft delete, resume and hard delete insert their audit row inside
the transaction that makes the change, so the route cannot write it; they
take the actor instead. Mocked connections, no database:
``tests/integration/serving/storage/test_audit_attribution_postgres.py`` runs the same
writers against PostgreSQL.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import MagicMock

from serving.audit import AuditActor
from serving.storage.audit_schema import ATTRIBUTION_COLUMNS, INSERT_COLUMNS, INSERT_SQL
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from serving.storage.postgres_operational import PostgresOperationalStore

_COLUMNS = INSERT_COLUMNS


class _Conn:
    """Records each statement, and whether it ran inside the transaction."""

    def __init__(self, fetchrow: dict[str, Any] | None = None, role: str | None = None) -> None:
        self.statements: list[tuple[str, tuple[Any, ...], bool]] = []
        self._fetchrow = fetchrow
        self._role = role
        self._depth = 0

    @asynccontextmanager
    async def transaction(self):
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append((sql, args, self._depth > 0))
        return "DELETE 1"

    async def fetchrow(self, sql: str, *args: Any):
        return self._fetchrow

    async def fetchval(self, sql: str, *args: Any):
        # The role a soft delete reads back from the account it marks deleted.
        return self._role if "RETURNING role" in sql else None

    async def fetch(self, sql: str, *args: Any):
        # The catalog read for users' columns: no phone column, so the phone
        # cleanup takes its simple branch.
        return []

    def audit_rows(self) -> list[tuple[dict[str, Any], bool]]:
        rows = []
        for sql, args, in_tx in self.statements:
            if sql == INSERT_SQL:
                row = dict(zip(_COLUMNS, args, strict=True))
                row["details"] = json.loads(row["details"]) if row["details"] else None
                rows.append((row, in_tx))
        return rows


def _store(conn: _Conn) -> PostgresOperationalStore:
    pool = MagicMock()

    @asynccontextmanager
    async def _acquire():
        yield conn

    pool.acquire = _acquire
    return PostgresOperationalStore(pool)


ADMIN = AuditActor.admin("u-admin", "192.0.2.10")


async def test_admin_soft_delete_audits_the_actor_in_its_transaction():
    """delete_user used to receive the admin and drop it from its row."""
    conn = _Conn()

    await _store(conn).delete_user(
        "u-target", admin_id="ops@example.test", reason="spam", email="t@example.test", actor=ADMIN
    )

    [(row, in_tx)] = conn.audit_rows()
    assert in_tx, "the audit row must commit or roll back with the deletion"
    assert row["action"] == "delete_user"
    assert (row["actor_type"], row["actor_id"], row["source_ip"]) == (
        "admin",
        "u-admin",
        "192.0.2.10",
    )
    assert (row["target_type"], row["target_id"], row["target_user_id"]) == (
        "user",
        "u-target",
        "u-target",
    )
    # The display identity is kept as context, like resume and hard delete.
    assert row["details"] == {
        "email": "t@example.test",
        "reason": "spam",
        "admin_id": "ops@example.test",
    }


async def test_a_soft_delete_records_the_role_the_account_had():
    """So the administrator-activity alerts can tell an administrator's deletion apart."""
    conn = _Conn(role="admin")

    await _store(conn).delete_user(
        "u-target", admin_id="ops@example.test", reason="spam", email="t@example.test", actor=ADMIN
    )

    [(row, _in_tx)] = conn.audit_rows()
    assert row["details"]["role"] == "admin"


async def test_self_service_delete_is_the_account_acting_on_itself():
    conn = _Conn(fetchrow={"status": "active", "role": "free"})

    await _store(conn).delete_user(
        "u-owner",
        reason="Deleted by the account owner",
        self_service=True,
        actor=AuditActor.user("u-owner", "192.0.2.11"),
    )

    [(row, in_tx)] = conn.audit_rows()
    assert in_tx
    assert (row["actor_type"], row["actor_id"]) == ("user", "u-owner")
    assert row["target_user_id"] == "u-owner"
    assert row["details"]["self_service"] is True
    # No administrator was involved, so none is named.
    assert "admin_id" not in row["details"]


async def test_a_delete_without_an_actor_records_none_but_still_its_target():
    conn = _Conn()

    await _store(conn).delete_user("u-target", admin_id="ops")

    [(row, _in_tx)] = conn.audit_rows()
    assert row["admin_ip"] == "unknown"
    assert row["actor_type"] is row["actor_id"] is row["source_ip"] is None
    # The method itself knows its target is the account it deletes.
    assert (row["target_type"], row["target_user_id"]) == ("user", "u-target")


async def test_resume_audits_the_actor_in_its_transaction():
    conn = _Conn(fetchrow={"status": "deleted", "hard_delete_pending": False})

    await _store(conn).resume_user("u-target", admin_id="ops", reason="appeal", actor=ADMIN)

    [(row, in_tx)] = conn.audit_rows()
    assert in_tx
    assert row["action"] == "resume_user"
    assert row["actor_id"] == "u-admin"
    assert row["target_user_id"] == "u-target"


async def test_resume_records_the_role_the_account_comes_back_with():
    conn = _Conn(fetchrow={"status": "deleted", "hard_delete_pending": False, "role": "admin"})

    await _store(conn).resume_user("u-target", admin_id="ops", reason="appeal", actor=ADMIN)

    [(row, _in_tx)] = conn.audit_rows()
    assert row["details"] == {"admin_id": "ops", "email": None, "reason": "appeal", "role": "admin"}


def _hard_delete_conn() -> _Conn:
    return _Conn(
        fetchrow={"status": "deleted", "hard_delete_pending": True, "hard_delete_claim_token": "c"}
    )


async def test_hard_delete_erases_rows_about_the_user_but_not_rows_by_actors():
    """Erasure reaches the user's own rows (``target_user_id``) and no actor column."""
    conn = _hard_delete_conn()

    await _store(conn).hard_delete_user("u-target", claim_token="c", admin_id="ops", actor=ADMIN)

    audit_deletes = [sql for sql, _args, _tx in conn.statements if "admin_audit_log" in sql]
    [erasure] = [sql for sql in audit_deletes if sql.startswith("DELETE")]
    # Every row whose target is the account, but for who made it an
    # administrator or took that away (the next test).
    assert erasure.startswith("DELETE FROM admin_audit_log WHERE target_user_id = $1 AND NOT ")
    assert "actor" not in erasure
    [(row, in_tx)] = conn.audit_rows()
    assert in_tx
    assert row["action"] == "hard_delete_user"
    assert (row["actor_type"], row["actor_id"]) == ("admin", "u-admin")
    assert row["target_user_id"] == "u-target"


async def test_hard_delete_keeps_admin_role_changes_reduced_to_the_change_in_its_transaction():
    """Erasing an account does not erase who made it an administrator.

    Neither an administrator's grant, or its removal, nor ``ADMIN_EMAILS``'s:
    the tests ``test_erasing_an_account_keeps_*`` in
    ``tests/integration/serving/servers/routers/admin/test_admin_actions_against_administrators_postgres.py``
    run the statements against PostgreSQL.
    """
    conn = _hard_delete_conn()

    await _store(conn).hard_delete_user("u-target", claim_token="c", admin_id="ops", actor=ADMIN)

    audit_writes = [
        (sql, args, in_tx)
        for sql, args, in_tx in conn.statements
        if "admin_audit_log" in sql and sql != INSERT_SQL
    ]
    [roles, promotions, erase] = [sql for sql, _args, _in_tx in audit_writes]
    # The rows kept are cut down before the rest go: an administrator's to the
    # role it set and the one before, ADMIN_EMAILS's to what raised the
    # account, without its address.
    assert roles.startswith(
        "UPDATE admin_audit_log SET details = jsonb_build_object('updated_fields', "
    )
    assert promotions == (
        "UPDATE admin_audit_log "
        "SET details = jsonb_build_object('trigger', details -> 'trigger') "
        f"WHERE target_user_id = $1 AND action = '{ADMIN_EMAILS_PROMOTION}'"
    )
    # The conditions that keep a row are the ones that reduced it, and only those.
    kept = [sql.split("WHERE target_user_id = $1 AND ")[1] for sql in (roles, promotions)]
    assert erase == "DELETE FROM admin_audit_log WHERE target_user_id = $1 " + " ".join(
        f"AND NOT {condition}" for condition in kept
    )
    assert all(args == ("u-target",) and in_tx for _sql, args, in_tx in audit_writes)


async def test_first_run_setup_is_attributed_to_bootstrap_not_an_account():
    conn = _Conn()

    created = await _store(conn).create_first_admin(
        user_id="u-first",
        login_name="Admin",
        password_hash="argon2-hash",
        user_name="Ops",
        marker_key="setup_completed_at",
        marker_value="2026-10-25T00:00:00+00:00",
        code_key="setup_code",
        actor=AuditActor.bootstrap("192.0.2.12"),
    )

    assert created is True
    [(row, in_tx)] = conn.audit_rows()
    assert in_tx
    assert row["action"] == "setup.admin_created"
    # Nobody had an account yet; the new administrator is the target, not the actor.
    assert (row["actor_type"], row["actor_id"], row["source_ip"]) == (
        "bootstrap",
        None,
        "192.0.2.12",
    )
    assert (row["target_type"], row["target_user_id"]) == ("user", "u-first")


async def test_the_audit_list_selects_the_attribution_columns():
    conn = _Conn(fetchrow={"total": 0})
    calls: list[str] = []

    async def _fetch(sql: str, *args: Any):
        calls.append(sql)
        return []

    conn.fetch = _fetch  # type: ignore[method-assign]
    await _store(conn).list_audit_log(target_user_id="u-1")

    [select] = calls
    for column in ATTRIBUTION_COLUMNS:
        assert column in select
    assert "target_user_id = $1" in select
