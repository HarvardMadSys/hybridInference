"""The playground reads the models that are off for the account of its session."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from serving.servers.routers import playground

pytestmark = pytest.mark.asyncio


def _store(membership_role: str, account_role: str = "internal") -> SimpleNamespace:
    return SimpleNamespace(
        get_user_preferences=AsyncMock(return_value={"disabled_models": ["off-by-the-platform"]}),
        get_organization_membership=AsyncMock(
            return_value={
                "organization_id": "o1",
                "role": membership_role,
                "account_role": account_role,
                "disabled_models": ["off-by-the-organization"],
            }
        ),
    )


@pytest.mark.parametrize(
    ("membership_role", "account_role"), [("admin", "internal"), ("member", "admin")]
)
async def test_the_list_of_the_organization_does_not_hold_an_administrator(
    membership_role, account_role
):
    store = _store(membership_role, account_role)

    caller = await playground._playground_caller({"user_id": "u1", "role": account_role}, store)

    assert caller["disabled_models"] == ["off-by-the-platform"]
