"""The writes that give ``ADMIN_EMAILS`` accounts the admin role, against real PostgreSQL.

``PostgresOperationalStore.initialize`` gives the admin role to the listed
accounts still at ``free`` whose address is verified, in one statement, by the
rule ``serving.auth.admin_emails`` applies at sign-in and at every token: while
``ADMIN_TWO_FACTOR_REQUIRED`` is on, only an account with a confirmed
authenticator is raised. The setting is read from the environment alone, so
turning it on means a restart, and that restart runs this seed.

Sign-in and every token raise one account through
``PostgresOperationalStore.promote_listed_account``, a write that decides the
rule again where it writes, so that a role given, an address changed or an
authenticator removed after the account was read is never overwritten. Every
account either write raises gets an ``admin_emails.promote`` audit row, by the
system, in the same transaction.

Run with: make test-db-local ARGS="tests/integration/serving/storage/test_admin_emails_seed_postgres.py"
"""

from __future__ import annotations

import json

import pytest

from serving.auth import two_factor as tf
from serving.config.settings import get_settings
from serving.storage.base import ADMIN_EMAILS_PROMOTION
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.utils.password import hash_password
from tests.fixtures.auth_helpers import seed_test_user

pytest_plugins = ["tests.fixtures.auth_backend"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

ENROLLED = "enrolled@example.edu"
UNPROVEN = "unproven@example.edu"
PENDING = "pending@example.edu"
WITHOUT = "without@example.edu"
GIVEN = "given@example.edu"
UNLISTED = "unlisted@example.edu"


@pytest.fixture
def pool(auth_backend, clean_auth_tables):
    return auth_backend[2].pool


@pytest.fixture
def listed(auth_env, monkeypatch):
    """Every address but ``UNLISTED`` is on ``ADMIN_EMAILS``, one of them in capitals."""
    settings = get_settings()
    monkeypatch.setattr(
        settings,
        "admin_emails",
        ", ".join([ENROLLED.upper(), UNPROVEN, PENDING, WITHOUT, GIVEN]),
    )
    return settings


async def _accounts(store: PostgresOperationalStore) -> dict[str, str]:
    """One account for each case: an authenticator, a setup never confirmed, neither.

    ``UNPROVEN`` has an authenticator too, and an address nobody proved.
    Returns each account's id by its address.
    """
    emails = (ENROLLED, UNPROVEN, PENDING, WITHOUT, GIVEN, UNLISTED)
    ids = {
        email: (await seed_test_user(store, email=email, email_verified=email != UNPROVEN))["id"]
        for email in emails
    }
    await store.update_user_fields(ids[GIVEN], role="internal")
    shown = {}
    for email in (PENDING, ENROLLED, UNPROVEN):
        shown[email] = tf.encrypt_secret(tf.generate_secret())
        await store.set_pending_two_factor(
            ids[email], shown[email], sid="enrolling", ttl_seconds=600, attempts=5
        )
    for email in (ENROLLED, UNPROVEN):
        assert await store.confirm_two_factor(
            ids[email],
            pending_secret_encrypted=shown[email],
            step=tf.current_step(),
            recovery_code_hashes=[],
            sid="enrolling",
            environment="browser",
        )
    return ids


async def _roles(pool) -> dict[str, str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT email, role FROM users")
    return {row["email"]: row["role"] for row in rows}


async def _promotions(pool) -> dict[str, list[tuple]]:
    """The promotion audit rows about this test's accounts, by the address of each.

    Each row as (actor type, actor id, source address, target type, target
    id, target_user_id, success, details).
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT u.email, a.actor_type, a.actor_id, a.source_ip, a.target_type, "
            "a.target_id, a.target_user_id, a.success, a.details "
            "FROM admin_audit_log a JOIN users u ON u.id = a.target_id "
            "WHERE a.action = $1 ORDER BY a.id",
            ADMIN_EMAILS_PROMOTION,
        )
    promotions: dict[str, list[tuple]] = {}
    for row in rows:
        promotions.setdefault(row["email"], []).append(
            (
                row["actor_type"],
                row["actor_id"],
                row["source_ip"],
                row["target_type"],
                row["target_id"],
                row["target_user_id"],
                row["success"],
                json.loads(row["details"]),
            )
        )
    return promotions


def _promoted(user_id: str, email: str, trigger: str) -> tuple:
    """The audit row of ``ADMIN_EMAILS`` raising *user_id*: by the system, from no address."""
    return (
        "system",
        None,
        None,
        "user",
        user_id,
        user_id,
        True,
        {"email": email, "trigger": trigger},
    )


async def test_with_a_second_factor_required_only_an_account_with_an_authenticator_is_raised(
    pool, listed, monkeypatch
):
    monkeypatch.setattr(listed, "admin_two_factor_required", True)
    store = PostgresOperationalStore(pool)
    ids = await _accounts(store)

    await store.initialize()

    assert await _roles(pool) == {
        ENROLLED: "admin",
        UNPROVEN: "free",
        PENDING: "free",
        WITHOUT: "free",
        GIVEN: "internal",
        UNLISTED: "free",
    }
    assert await _promotions(pool) == {ENROLLED: [_promoted(ids[ENROLLED], ENROLLED, "startup")]}


async def test_without_the_requirement_every_listed_free_proven_account_is_raised(
    pool, listed, monkeypatch
):
    monkeypatch.setattr(listed, "admin_two_factor_required", False)
    store = PostgresOperationalStore(pool)
    ids = await _accounts(store)

    await store.initialize()

    assert await _roles(pool) == {
        ENROLLED: "admin",
        UNPROVEN: "free",
        PENDING: "admin",
        WITHOUT: "admin",
        GIVEN: "internal",
        UNLISTED: "free",
    }
    recorded = {
        email: [_promoted(ids[email], email, "startup")] for email in (ENROLLED, PENDING, WITHOUT)
    }
    assert await _promotions(pool) == recorded

    # The next start finds them administrators already: nothing to raise or record.
    await store.initialize()
    assert await _promotions(pool) == recorded


# --- one account at sign-in or a token ------------------------------------------


@pytest.mark.parametrize(
    ("email", "require_authenticator", "raised"),
    [
        (WITHOUT, False, True),
        (PENDING, False, True),
        (ENROLLED, True, True),
        (WITHOUT, True, False),
        (PENDING, True, False),
        (UNPROVEN, False, False),
        (UNPROVEN, True, False),
        (GIVEN, False, False),
    ],
    ids=[
        "proven",
        "setup-never-confirmed-but-not-required",
        "authenticator-required-and-present",
        "authenticator-required-none",
        "authenticator-required-setup-never-confirmed",
        "unproven",
        "unproven-with-authenticator",
        "given-another-role",
    ],
)
async def test_the_write_raises_only_an_account_the_rule_still_holds_for(
    pool, listed, email, require_authenticator, raised
):
    store = PostgresOperationalStore(pool)
    ids = await _accounts(store)
    before = await _roles(pool)

    # As sign-in passes it: the address as the account was read, in any case.
    assert (
        await store.promote_listed_account(
            ids[email],
            email=f" {email.upper()} ",
            require_authenticator=require_authenticator,
            trigger="sign_in",
        )
        is raised
    )

    assert await _roles(pool) == ({**before, email: "admin"} if raised else before)
    assert await _promotions(pool) == (
        {email: [_promoted(ids[email], email, "sign_in")]} if raised else {}
    )


async def test_an_account_changed_after_it_was_read_is_left_as_it_is(pool, listed):
    # Each was read listed, verified and free; before the write, an
    # administrator gave one a role, another moved to an address of its own,
    # and the third's address was marked unverified.
    store = PostgresOperationalStore(pool)
    ids = await _accounts(store)
    await store.update_user_fields(ids[WITHOUT], role="pro")
    await store.update_user_fields(ids[PENDING], email="moved@example.edu")
    await store.update_user_fields(ids[ENROLLED], email_verified=False)

    for email in (WITHOUT, PENDING, ENROLLED):
        assert not await store.promote_listed_account(
            ids[email], email=email, require_authenticator=False, trigger="token"
        )

    roles = await _roles(pool)
    assert (roles[WITHOUT], roles["moved@example.edu"], roles[ENROLLED]) == ("pro", "free", "free")
    assert await _promotions(pool) == {}


async def test_a_sign_ins_write_requires_the_password_hash_it_checked(pool, listed):
    """A password reset or changed before the sign-in's write leaves the account as it is.

    That sign-in is refused (``create_session`` requires the same hash), so
    its write must raise nothing; one with the password the account has now
    raises it, as a token's, which checks no password, does.
    """
    store = PostgresOperationalStore(pool)
    ids = await _accounts(store)
    checked = (await store.get_user_by_id(ids[WITHOUT]))["password_hash"]
    await store.set_user_password(ids[WITHOUT], hash_password("Brand-New-Pass-123!"))

    assert not await store.promote_listed_account(
        ids[WITHOUT],
        email=WITHOUT,
        require_authenticator=False,
        trigger="sign_in",
        password_hash=checked,
    )
    assert (await _roles(pool))[WITHOUT] == "free"
    assert await _promotions(pool) == {}

    current = (await store.get_user_by_id(ids[WITHOUT]))["password_hash"]
    assert await store.promote_listed_account(
        ids[WITHOUT],
        email=WITHOUT,
        require_authenticator=False,
        trigger="sign_in",
        password_hash=current,
    )
    assert await store.promote_listed_account(
        ids[PENDING], email=PENDING, require_authenticator=False, trigger="token"
    )
    roles = await _roles(pool)
    assert (roles[WITHOUT], roles[PENDING]) == ("admin", "admin")
    assert await _promotions(pool) == {
        WITHOUT: [_promoted(ids[WITHOUT], WITHOUT, "sign_in")],
        PENDING: [_promoted(ids[PENDING], PENDING, "token")],
    }


async def test_an_account_is_raised_and_recorded_once(pool, listed, monkeypatch):
    monkeypatch.setattr(listed, "admin_two_factor_required", False)
    store = PostgresOperationalStore(pool)
    ids = await _accounts(store)

    assert await store.promote_listed_account(
        ids[WITHOUT], email=WITHOUT, require_authenticator=False, trigger="token"
    )
    # Every later token, and a gateway start, find it an administrator already.
    assert not await store.promote_listed_account(
        ids[WITHOUT], email=WITHOUT, require_authenticator=False, trigger="token"
    )
    await store.initialize()

    promotions = await _promotions(pool)
    assert promotions[WITHOUT] == [_promoted(ids[WITHOUT], WITHOUT, "token")]
    assert sorted(promotions) == sorted([ENROLLED, PENDING, WITHOUT])
