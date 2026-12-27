"""``0048_broadcast_retries``: failures recorded so far, and the release before it."""

from __future__ import annotations

import pytest

from tests.fixtures import migrations as mig

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]

REVISION = "0048_broadcast_retries"
PREVIOUS = "0047_phone_attempt_purpose"

FAILURES = {
    "bounced": "Cloudflare accepted the message, but the recipient address bounced permanently.",
    "suppressed": "Cloudflare will not send to this address: it is on the account's "
    "suppression list. (Cloudflare answered HTTP 400: 10205.)",
    "limited": "Cloudflare is rate-limiting this account. Wait a minute and try again.",
    "unknown": None,
}


async def test_addresses_already_reported_undeliverable_are_marked():
    async with mig.migrated_database(PREVIOUS) as name:
        async with mig.connected(name) as conn:
            await conn.execute(
                "INSERT INTO email_broadcasts (id, subject, body_html, body_text, created_by) "
                "VALUES ('b', 's', 'h', 't', 'admin')"
            )
            for user_id, error in FAILURES.items():
                # As the release before this one writes a recipient.
                await conn.execute(
                    "INSERT INTO email_broadcast_recipients "
                    "(broadcast_id, user_id, email, status, error) "
                    "VALUES ('b', $1, $1 || '@example.test', 'failed', $2)",
                    user_id,
                    error,
                )
        await mig.upgrade(name, REVISION)
        async with mig.connected(name) as conn:
            rows = await conn.fetch(
                "SELECT user_id, attempt, address_invalid FROM email_broadcast_recipients"
            )
    assert {row["user_id"] for row in rows if row["address_invalid"]} == {"bounced", "suppressed"}
    assert {row["attempt"] for row in rows} == {0}
