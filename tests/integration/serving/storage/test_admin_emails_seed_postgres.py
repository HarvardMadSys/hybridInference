"""The ``ADMIN_EMAILS`` seed at a gateway start, against real PostgreSQL.

``PostgresOperationalStore.initialize`` gives the admin role to the listed
accounts still at ``free`` whose address is verified, in one statement, by the
rule ``serving.auth.admin_emails`` applies at sign-in and at every token: while
``ADMIN_TWO_FACTOR_REQUIRED`` is on, only an account with a confirmed
authenticator is raised. The setting is read from the environment alone, so
turning it on means a restart, and that restart runs this seed.

Run with: make test-db-local ARGS="tests/integration/serving/storage/test_admin_emails_seed_postgres.py"
"""

from __future__ import annotations

import pytest

from serving.auth import two_factor as tf
from serving.config.settings import get_settings
from serving.storage.postgres_operational import PostgresOperationalStore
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


async def _accounts(store: PostgresOperationalStore) -> None:
    """One account for each case: an authenticator, a setup never confirmed, neither.

    ``UNPROVEN`` has an authenticator too, and an address nobody proved.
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


async def _roles(pool) -> dict[str, str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT email, role FROM users")
    return {row["email"]: row["role"] for row in rows}


async def test_with_a_second_factor_required_only_an_account_with_an_authenticator_is_raised(
    pool, listed, monkeypatch
):
    monkeypatch.setattr(listed, "admin_two_factor_required", True)
    store = PostgresOperationalStore(pool)
    await _accounts(store)

    await store.initialize()

    assert await _roles(pool) == {
        ENROLLED: "admin",
        UNPROVEN: "free",
        PENDING: "free",
        WITHOUT: "free",
        GIVEN: "internal",
        UNLISTED: "free",
    }


async def test_without_the_requirement_every_listed_free_proven_account_is_raised(
    pool, listed, monkeypatch
):
    monkeypatch.setattr(listed, "admin_two_factor_required", False)
    store = PostgresOperationalStore(pool)
    await _accounts(store)

    await store.initialize()

    assert await _roles(pool) == {
        ENROLLED: "admin",
        UNPROVEN: "free",
        PENDING: "admin",
        WITHOUT: "admin",
        GIVEN: "internal",
        UNLISTED: "free",
    }
