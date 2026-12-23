"""The signup allowlist's matching, as PostgreSQL answers it.

``is_signup_domain_allowed`` takes the domain after the last ``@``, trimmed and
lower-cased. An exact row matches that domain. A wildcard row (stored without
its ``*.``) matches one or many subdomain levels below it, but not the domain
itself. Exact and wildcard rows for one domain coexist. Input without a domain
matches nothing.
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from serving.storage.postgres_operational import PostgresOperationalStore
from tests.fixtures import postgres

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]


async def _clear(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM signup_allowed_domains")


@pytest_asyncio.fixture
async def store():
    pool = await postgres.create_pool(min_size=1, max_size=2)
    op_store = PostgresOperationalStore(pool)
    await op_store.initialize()
    await _clear(pool)
    try:
        yield op_store
    finally:
        await _clear(pool)
        await pool.close()


@pytest.mark.parametrize(
    ("allowlist", "expected"),
    [
        pytest.param(
            [("acme.com", False)],
            {"alice@ACME.com": True, "alice@  acme.com  ": True},
            id="exact-match-ignores-case",
        ),
        pytest.param(
            [("acme.com", True)],
            {"alice@a.acme.com": True, "alice@a.b.acme.com": True},
            id="wildcard-matches-one-and-many-levels",
        ),
        # *.acme.com leaves acme.com itself to an exact row an admin adds.
        pytest.param(
            [("acme.com", True)],
            {"alice@acme.com": False},
            id="wildcard-does-not-match-the-bare-suffix",
        ),
        pytest.param(
            [("acme.com", False), ("foo.io", True)],
            {"alice@evil.example": False, "alice@notacme.com": False},
            id="no-match",
        ),
        # Nothing matches here; the signup policy treats an empty list as open.
        pytest.param([], {"alice@anything.com": False}, id="empty-list"),
        # Only the domain counts, so "@acme.com" matches.
        pytest.param(
            [("acme.com", False)],
            {"not-an-email": False, "alice@": False, "@acme.com": True, "": False},
            id="malformed-email",
        ),
        pytest.param(
            [("acme.com", False), ("acme.com", True)],
            {"alice@acme.com": True, "alice@x.acme.com": True},
            id="exact-and-wildcard-coexist",
        ),
        # EmailStr hands over the Unicode form; entries are stored as xn--.
        pytest.param(
            [("xn--bcher-kva.de", False), ("xn--fsqu00a.xn--fiqs8s", True)],
            {
                "ana@bücher.de": True,
                "ana@xn--bcher-kva.de": True,
                "ana@mail.例子.中国": True,
                "ana@bucher.de": False,
            },
            id="internationalized-domain-in-either-form",
        ),
    ],
)
async def test_an_email_domain_is_matched_against_the_allowlist(
    store: PostgresOperationalStore,
    allowlist: list[tuple[str, bool]],
    expected: dict[str, bool],
):
    for domain, is_wildcard in allowlist:
        await store.add_signup_allowed_domain(
            domain=domain, is_wildcard=is_wildcard, created_by=None
        )
    answers = {email: await store.is_signup_domain_allowed(email) for email in expected}
    assert answers == expected
