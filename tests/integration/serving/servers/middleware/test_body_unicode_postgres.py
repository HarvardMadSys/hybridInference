"""Text that is not valid Unicode is a 400 through the whole gateway, never a 500.

``create_app()`` serves each request here behind every middleware it runs behind
in a deployment, over PostgreSQL. A ``\\ud800`` escape decodes to a lone
surrogate, which asyncpg cannot send as text and PostgreSQL refuses as the
``\\ud800`` it becomes in ``jsonb``: the route failed at the write, a 500, until
``RequestBodyUnicodeMiddleware`` refused the body before the route had it.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from serving.servers.auth import generate_api_key, hash_api_key
from serving.servers.middleware.body_unicode import INVALID_UNICODE_DETAIL
from tests.fixtures.auth_helpers import login_and_get_auth_headers, seed_test_user

if TYPE_CHECKING:
    from httpx import AsyncClient

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

ADMIN = {"Authorization": "Bearer test-admin-token-of-at-least-32-chars"}
#: Each body below is sent as written: an escape stays the six characters it is.
JSON = {"content-type": "application/json"}


async def _account(store) -> dict:
    return await seed_test_user(store, email=f"unicode_{uuid4().hex[:12]}@signuptest.dev")


async def test_a_key_for_a_project_named_in_invalid_unicode_is_a_400(
    auth_client: AsyncClient, require_db
):
    """The project went to the key's row as text, which asyncpg could not encode."""
    user = await _account(require_db)
    headers = await login_and_get_auth_headers(
        auth_client, email=user["email"], password=user["password"]
    )

    response = await auth_client.post(
        "/user/api-keys",
        headers={**headers, **JSON},
        content=b'{"name": "ci", "project_id": "proj\\ud800"}',
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_UNICODE_DETAIL
    listed = await auth_client.get("/user/api-keys/all", headers=headers)
    assert listed.json()["keys"] == []


async def test_key_metadata_in_invalid_unicode_is_a_400(auth_client: AsyncClient, require_db):
    """Key metadata is stored as jsonb, which refuses the escape a lone surrogate becomes."""
    user = await _account(require_db)
    api_key = generate_api_key()
    await require_db.create_key(
        key_hash=hash_api_key(api_key),
        key_prefix=api_key[:12],
        user_id=user["id"],
        account_id=user["id"],
        quota_daily_cost_usd=Decimal("10.00"),
        metadata={"team": "research"},
    )

    response = await auth_client.patch(
        f"/admin/api-keys/{user['id']}",
        headers={**ADMIN, **JSON},
        content=b'{"metadata": {"team": "re\\udfffsearch"}}',
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == INVALID_UNICODE_DETAIL
    assert (await require_db.get_key_detail(user["id"]))["metadata"] == {"team": "research"}


async def test_key_metadata_with_an_escaped_pair_is_stored_as_the_character(
    auth_client: AsyncClient, require_db
):
    user = await _account(require_db)
    api_key = generate_api_key()
    await require_db.create_key(
        key_hash=hash_api_key(api_key),
        key_prefix=api_key[:12],
        user_id=user["id"],
        account_id=user["id"],
        quota_daily_cost_usd=Decimal("10.00"),
    )

    response = await auth_client.patch(
        f"/admin/api-keys/{user['id']}",
        headers={**ADMIN, **JSON},
        content=b'{"metadata": {"team": "re\\ud83d\\ude00search"}}',
    )

    assert response.status_code == 200, response.text
    detail = await require_db.get_key_detail(user["id"])
    assert detail["metadata"] == {"team": "re\U0001f600search"}
