"""Bindings of an application's handles to accounts, as the writes of two stores share them."""

from __future__ import annotations

import hashlib
from typing import Any

from serving.storage.utils import command_tag_count


async def lock_application_accounts(conn: Any, application: str) -> None:
    """Hold *application*'s bindings until the transaction ends."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock("
        "hashtextextended('hybridinference:application-accounts:' || $1, 0))",
        application,
    )


def _retired_handle_hash(user_id: str) -> str:
    """What stands in a disconnected binding for its handle: the hash of no handle.

    A handle has no colon (:func:`serving.utils.application_accounts.valid_handle`).
    """
    return hashlib.sha256(f"disconnected:{user_id}".encode()).hexdigest()


async def retire_made_account(
    conn: Any, *, application: str, user_id: str, keep_handle: str | None = None
) -> int:
    """Leave the account *application* made under no handle, unless *keep_handle* has it.

    Its row stays: it counts against the accounts the application may make in an
    hour, which giving up a handle must not give back. The caller holds
    :func:`lock_application_accounts`.

    Returns:
        How many rows changed: 1, or 0 when nothing had to.
    """
    retired = _retired_handle_hash(user_id)
    changed = await conn.execute(
        "UPDATE application_accounts SET handle_hash = $3 "
        "WHERE user_id = $1 AND application = $2 AND handle_hash NOT IN ($3, $4)",
        user_id,
        application,
        retired,
        keep_handle or retired,
    )
    return command_tag_count(changed)


async def disconnect_application(conn: Any, *, user_id: str, key_prefix: str) -> bool:
    """Undo every binding of the account to the application its key is for.

    In the transaction that revokes the key, which holds the account's key lock.
    For a key of the account's an application received; any other undoes nothing.
    The application's handle then stands for no account here, so it gets no
    further key on this one, and any other key it has on the account, one made
    meanwhile say, is revoked too.

    An account the application made stays counted (:func:`retire_made_account`).

    Returns:
        Whether a binding was undone.
    """
    application = await conn.fetchval(
        "SELECT metadata->>'callback_host' FROM api_keys "
        "WHERE user_id = $1 AND key_prefix = $2 "
        "AND metadata->>'created_by' = 'api_key_authorization'",
        user_id,
        key_prefix,
    )
    if application is None:
        return False
    await lock_application_accounts(conn, application)
    unlinked = await conn.execute(
        "DELETE FROM application_account_links WHERE user_id = $1 AND application = $2",
        user_id,
        application,
    )
    retired = await retire_made_account(conn, application=application, user_id=user_id)
    if not command_tag_count(unlinked) + retired:
        return False
    await conn.execute(
        "UPDATE api_keys SET status = 'revoked', revoked_at = NOW() "
        "WHERE user_id = $1 AND status = 'active' "
        "AND metadata->>'created_by' = 'api_key_authorization' "
        "AND metadata->>'callback_host' = $2",
        user_id,
        application,
    )
    return True
