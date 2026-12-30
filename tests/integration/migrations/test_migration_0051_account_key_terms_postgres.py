"""``0051_account_key_terms``: an account's key expiry and suspension, recorded beside its keys."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

REVISION = "0051_account_key_terms"
PREVIOUS = "0050_application_account_links"

NOW = datetime.now(UTC).replace(microsecond=0)
SOON, LATER, PASSED = NOW + timedelta(days=1), NOW + timedelta(days=9), NOW - timedelta(days=1)

#: How the release before this one writes an administrator's change: to every
#: unrevoked key of the account, and to nothing else.
_UPDATE = "UPDATE api_keys SET {} = $2 WHERE user_id = $1 AND status <> 'revoked'"
_SET_STATUS, _SET_EXPIRY = _UPDATE.format("status"), _UPDATE.format("expires_at")
#: How it revokes one, for its owner.
_REVOKE = "UPDATE api_keys SET status = 'revoked', revoked_at = NOW() WHERE key_prefix = $1"


async def _account(conn: Any, user_id: str) -> None:
    await conn.execute(
        "INSERT INTO users (id, email, password_hash) VALUES ($1, $1 || '@example.com', 'x')",
        user_id,
    )


async def _key(
    conn: Any,
    user_id: str,
    name: str,
    *,
    status: str = "active",
    expires_at: datetime | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO api_keys (key_hash, key_prefix, user_id, account_id, status, expires_at) "
        "VALUES ('hash-' || $2, $2, $1, $1, $3, $4)",
        user_id,
        name,
        status,
        expires_at,
    )


async def _terms(conn: Any) -> dict[str, tuple[bool, datetime | None]]:
    rows = await conn.fetch("SELECT user_id, suspended, expires_at FROM account_key_terms")
    return {row["user_id"]: (row["suspended"], row["expires_at"]) for row in rows}


async def test_the_restrictions_in_force_are_recorded_and_no_revoked_key_becomes_one():
    async with mig.migrated_database(PREVIOUS) as scratch:
        async with mig.connected(scratch) as conn:
            for user_id in ("suspended", "expiring", "expired", "both", "free", "past"):
                await _account(conn, user_id)
            await _key(conn, "suspended", "k-s1", status="suspended")
            await _key(conn, "suspended", "k-s2")
            await _key(conn, "expiring", "k-e1", expires_at=LATER)
            await _key(conn, "expiring", "k-e2", expires_at=SOON)
            await _key(conn, "expiring", "k-e3")
            # A revoked key's expiry, however early, is history.
            await _key(conn, "expiring", "k-e4", status="revoked", expires_at=PASSED)
            await _key(conn, "expired", "k-x1", expires_at=PASSED)
            await _key(conn, "both", "k-b1", status="suspended", expires_at=SOON)
            await _key(conn, "free", "k-f1")
            await _key(conn, "past", "k-p1", status="revoked", expires_at=PASSED)
            # An administrator may mint a key for an id that is no account.
            await _key(conn, "nobody", "k-n1", expires_at=SOON)

        await mig.upgrade(scratch, REVISION)
        # The revision again, on a database that has its objects.
        await mig.downgrade(scratch, PREVIOUS)
        await mig.upgrade(scratch, REVISION)

        async with mig.connected(scratch) as conn:
            terms = await _terms(conn)
            quotas = await conn.fetchval("SELECT COUNT(*) FROM account_quotas")

    assert terms == {
        "suspended": (True, None),
        "expiring": (False, SOON),
        "expired": (False, PASSED),
        "both": (True, SOON),
    }
    # No account gets a quota record it did not have, which would be its quota.
    assert quotas == 0


@pytest.mark.parametrize(
    ("restrict", "value", "recorded"),
    [
        (_SET_STATUS, "suspended", (True, None)),
        (_SET_EXPIRY, SOON, (False, SOON)),
        (_SET_EXPIRY, PASSED, (False, PASSED)),
    ],
    ids=["suspended", "expiring", "expired"],
)
async def test_a_restriction_the_previous_release_sets_outlives_the_keys_it_revokes(
    restrict, value, recorded
):
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await _account(conn, "u")
        await _key(conn, "u", "k-1")
        await _key(conn, "u", "k-2")

        await conn.execute(restrict, "u", value)
        set_by_it = await _terms(conn)
        for name in ("k-1", "k-2"):
            await conn.execute(_REVOKE, name)
        after_the_revoke = await _terms(conn)

    assert set_by_it == after_the_revoke == {"u": recorded}


@pytest.mark.parametrize("expiry", [LATER, None], ids=["extended", "cleared"])
async def test_a_restriction_the_previous_release_lifts_is_lifted(expiry):
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await _account(conn, "u")
        await _key(conn, "u", "k-1", status="suspended", expires_at=PASSED)
        await _key(conn, "u", "k-2", status="suspended", expires_at=SOON)
        await _key(conn, "u", "k-gone", status="revoked", expires_at=PASSED)
        both = await _terms(conn)

        await conn.execute(_SET_STATUS, "u", "active")
        resumed = await _terms(conn)
        await conn.execute(_SET_EXPIRY, "u", expiry)
        extended = await _terms(conn)

    assert both == {"u": (True, PASSED)}
    assert resumed == {"u": (False, PASSED)}
    assert extended == {"u": (False, expiry)}


@pytest.mark.parametrize(
    ("replacement", "expiry"),
    [(None, None), (None, LATER), (LATER, LATER)],
    ids=["clear-null", "extend-null", "confirm-later"],
)
async def test_an_old_expiry_patch_replaces_a_deadline_no_live_key_carries(replacement, expiry):
    async with mig.migrated_database(PREVIOUS) as scratch:
        async with mig.connected(scratch) as conn:
            await _account(conn, "u")
            await _key(conn, "u", "k-first", expires_at=PASSED)
        await mig.upgrade(scratch, REVISION)

        async with mig.connected(scratch) as conn:
            # The previous release sees no expiry to inherit after the owner's
            # revoke. Its replacement takes just the expiry requested, if any.
            await conn.execute(_REVOKE, "k-first")
            await _key(conn, "u", "k-next", expires_at=replacement)
            assert await _terms(conn) == {"u": (False, PASSED)}

            assert await conn.execute(_SET_EXPIRY, "u", expiry) == "UPDATE 1"
            changed = await _terms(conn)
            await conn.execute(_REVOKE, "k-next")
            after_revoke = await _terms(conn)

    assert changed == after_revoke == {"u": (False, expiry)}


@pytest.mark.parametrize("replacement", [None, LATER], ids=["no-expiry", "later"])
async def test_an_old_insert_status_change_or_rotation_does_not_lift_expiry(replacement):
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await _account(conn, "u")
        await _key(conn, "u", "k-first", expires_at=PASSED)
        await conn.execute(_REVOKE, "k-first")
        await _key(conn, "u", "k-next", expires_at=replacement)
        assert await _terms(conn) == {"u": (False, PASSED)}
        await conn.execute(_SET_STATUS, "u", "suspended")
        assert await _terms(conn) == {"u": (True, PASSED)}
        await conn.execute(_SET_STATUS, "u", "active")
        assert await _terms(conn) == {"u": (False, PASSED)}

        # Rotation names expires_at too, but the old release sees only the live key.
        rotated = await conn.execute(
            "UPDATE api_keys SET key_hash = 'hash-rotated', key_prefix = 'k-rotated', "
            "api_key_encrypted = NULL, expires_at = LEAST(expires_at, $1::timestamptz) "
            "WHERE account_id = 'u' AND key_prefix = 'k-next' AND status = 'active'",
            replacement,
        )
        assert rotated == "UPDATE 1"
        assert await _terms(conn) == {"u": (False, PASSED)}
        await conn.execute(_REVOKE, "k-rotated")
        assert await _terms(conn) == {"u": (False, PASSED)}


async def test_a_key_lifted_on_its_own_leaves_what_the_others_hold():
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await _account(conn, "u")
        await _key(conn, "u", "k-1", status="suspended", expires_at=SOON)
        await _key(conn, "u", "k-2", status="suspended", expires_at=LATER)

        await conn.execute(
            "UPDATE api_keys SET status = 'active', expires_at = NULL WHERE key_prefix = 'k-1'"
        )
        terms = await _terms(conn)

    assert terms == {"u": (True, LATER)}


async def test_a_requests_own_write_to_its_key_records_nothing():
    """``last_used_at`` is written while requests are served: the trigger does not run for it."""
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await _account(conn, "u")
        await _key(conn, "u", "k-1", expires_at=SOON)
        await conn.execute("DELETE FROM account_key_terms")

        await conn.execute("UPDATE api_keys SET last_used_at = NOW() WHERE key_prefix = 'k-1'")
        terms = await _terms(conn)

    assert terms == {}


async def test_the_record_leaves_with_its_account():
    async with mig.migrated_database(REVISION) as scratch, mig.connected(scratch) as conn:
        await _account(conn, "u")
        await _key(conn, "u", "k-1", status="suspended")

        await conn.execute("DELETE FROM api_keys WHERE user_id = 'u'")
        await conn.execute("DELETE FROM users WHERE id = 'u'")
        terms = await _terms(conn)

    assert terms == {}
