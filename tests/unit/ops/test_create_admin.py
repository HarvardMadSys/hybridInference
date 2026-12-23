"""``create_admin.py`` promotes only an account its operator can recognise as theirs.

Promoting kept the password the account's owner chose when signing up, and the
script promoted whatever row had the address: someone who registered a coming
maintainer's address, without verifying it, signed in as an administrator once
an operator ran the script for that address, past the approval queue too. Now
an unverified or inactive account is refused unless ``--promote-unverified`` is
given, and every promotion shows the account and asks the operator to type its
address, unless ``--yes`` is given.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from ops.admin import create_admin

EMAIL = "maintainer@example.org"


def _account(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "u-1",
        "email": EMAIL,
        "role": "free",
        "status": "active",
        "email_verified": True,
        "created_at": datetime(2026, 11, 30, 9, 15, tzinfo=UTC),
        "has_password": True,
        "has_phone": False,
        "identities": 0,
        "live_keys": 0,
    } | overrides


class _Conn:
    def __init__(self, account: dict[str, Any] | None, result: str = "UPDATE 1") -> None:
        self.account = account
        self.result = result
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        assert args == (EMAIL,)
        return self.account

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return self.result


class _Pool:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn

    def acquire(self) -> _Pool:
        return self

    async def __aenter__(self) -> _Conn:
        return self.conn

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.fixture
def conn(monkeypatch) -> _Conn:
    """The connection the script reaches, holding an account that may be promoted."""
    connection = _Conn(_account())

    async def create_pool(**_kwargs: Any) -> _Pool:
        return _Pool(connection)

    monkeypatch.setattr(create_admin.asyncpg, "create_pool", create_pool)
    return connection


async def _run(**flags: Any) -> None:
    await create_admin._run(EMAIL, EMAIL, None, {}, **flags)


def _answer(monkeypatch, reply: str | None) -> list[str]:
    """Answer the confirmation with *reply*, or with end of input when None."""
    asked: list[str] = []

    def fake_input(prompt: str) -> str:
        asked.append(prompt)
        if reply is None:
            raise EOFError
        return reply

    monkeypatch.setattr("builtins.input", fake_input)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "problem"),
    [
        ({"email_verified": False}, "its email address was never verified"),
        ({"status": "pending_approval"}, "its status is pending_approval"),
        ({"status": "suspended"}, "its status is suspended"),
    ],
)
async def test_an_account_not_known_to_be_its_owners_is_refused(
    conn, monkeypatch, capsys, state, problem
):
    conn.account = _account(**state)
    asked = _answer(monkeypatch, EMAIL)

    with pytest.raises(SystemExit) as refused:
        await _run(assume_yes=True)

    assert refused.value.code == 1
    assert conn.executed == []
    assert asked == []
    err = capsys.readouterr().err
    assert problem in err
    assert "--promote-unverified" in err


@pytest.mark.asyncio
async def test_the_account_is_shown_and_promoted_once_its_address_is_typed(
    conn, monkeypatch, capsys
):
    conn.account = _account(has_phone=True, identities=1, live_keys=2)
    asked = _answer(monkeypatch, f"  {EMAIL.upper()} ")

    await _run()

    assert asked == [f"Type {EMAIL} to promote this account to admin: "]
    assert len(conn.executed) == 1
    out = capsys.readouterr().out
    assert "created:        2026-11-30T09:15+00:00" in out
    assert "email verified: yes" in out
    assert "signs in with:  a password, a mobile number, 1 single sign-on identity" in out
    assert "live API keys:  2" in out
    assert f"Promoted existing user to admin: {EMAIL}" in out


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["someone-else@example.org", "", None])
async def test_nothing_is_promoted_without_the_address(conn, monkeypatch, reply):
    _answer(monkeypatch, reply)

    with pytest.raises(SystemExit) as refused:
        await _run()

    assert refused.value.code == 1
    assert conn.executed == []


@pytest.mark.asyncio
async def test_an_account_that_changed_meanwhile_is_not_reported_promoted(conn, capsys):
    conn.result = "UPDATE 0"

    with pytest.raises(SystemExit) as refused:
        await _run(assume_yes=True)

    assert refused.value.code == 1
    assert "changed meanwhile" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_an_administrator_is_left_alone(conn, monkeypatch):
    conn.account = _account(role="admin", email_verified=False)
    _answer(monkeypatch, None)

    await _run()

    assert conn.executed == []


@pytest.mark.asyncio
async def test_a_password_too_long_to_confirm_with_creates_no_account(conn, capsys):
    conn.account = None

    with pytest.raises(SystemExit) as refused:
        await create_admin._run(EMAIL, EMAIL, "Aa1" + "x" * 1022, {})

    assert refused.value.code == 1
    assert conn.executed == []
    assert "at most 1024 characters" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_mixed_case_address_is_stored_as_sign_in_looks_it_up(conn):
    conn.account = None

    # The fake connection asserts that the lookup used the lowercase address.
    await create_admin._run(" Maintainer@Example.ORG ", "maintainer", "Correct-horse-9", {})

    ((_sql, args),) = conn.executed
    assert args[1] == EMAIL
