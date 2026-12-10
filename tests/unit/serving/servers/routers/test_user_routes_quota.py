"""Tests for the role's default quota a new key takes at signup or regenerate."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from serving.config.runtime_settings import RUNTIME_SETTINGS_REGISTRY
from serving.servers.routers.user_routes import get_default_daily_quota_for_role


@pytest.mark.asyncio
async def test_picks_role_specific_runtime_setting():
    rt = AsyncMock()
    rt.get_float.return_value = 250.0
    quota = await get_default_daily_quota_for_role("pro", rt)
    rt.get_float.assert_awaited_once_with("user_daily_quota_pro")
    assert quota == Decimal("250.0")


@pytest.mark.asyncio
async def test_a_role_without_a_quota_setting_takes_the_free_tiers():
    rt = AsyncMock()
    rt.get_float.return_value = 12.5
    quota = await get_default_daily_quota_for_role("ghost", rt)
    rt.get_float.assert_awaited_once_with("user_daily_quota_free")
    assert quota == Decimal("12.5")


@pytest.mark.parametrize("role", ["free", "pro", "internal", "admin", "ghost"])
@pytest.mark.asyncio
async def test_without_runtime_settings_the_registered_default_applies(role):
    key = f"user_daily_quota_{role}"
    expected = RUNTIME_SETTINGS_REGISTRY.get(
        key, RUNTIME_SETTINGS_REGISTRY["user_daily_quota_free"]
    )
    quota = await get_default_daily_quota_for_role(role, None)
    assert quota == Decimal(str(expected["default"]))
