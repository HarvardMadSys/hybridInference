"""Verify the OperationalStore ABC: the methods it declares, and a default it implements."""

import pytest

from serving.storage.base import OperationalStore, PasswordChangedError


class _Accounts:
    """Just what ``OperationalStore.set_user_password``'s default reads and writes."""

    def __init__(self, **hashes: str) -> None:
        self.hashes = hashes

    async def get_user_by_id(self, user_id: str) -> dict | None:
        if user_id not in self.hashes:
            return None
        return {"id": user_id, "password_hash": self.hashes[user_id]}

    async def update_user_fields(self, user_id: str, **fields) -> None:
        if user_id in self.hashes:
            self.hashes[user_id] = fields["password_hash"]


async def test_the_default_password_write_compares_the_password_it_replaces():
    accounts = _Accounts(owner="hash-checked")
    write = OperationalStore.set_user_password

    assert await write(accounts, "owner", "hash-new", replacing="hash-checked") is True
    assert accounts.hashes == {"owner": "hash-new"}
    # Replaced since the caller checked it: refused, nothing written.
    with pytest.raises(PasswordChangedError):
        await write(accounts, "owner", "hash-other", replacing="hash-checked")
    assert accounts.hashes == {"owner": "hash-new"}
    # Gone since: nothing to write, as the PostgreSQL store answers.
    assert await write(accounts, "deleted", "hash-new", replacing="hash-checked") is False
    assert accounts.hashes == {"owner": "hash-new"}
    # A write that checked no password (an operator's reset) compares nothing.
    assert await write(accounts, "owner", "hash-reset") is True
    assert accounts.hashes == {"owner": "hash-reset"}
