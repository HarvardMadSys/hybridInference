"""Tests for the role's default quota a new key takes at signup or regenerate."""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from serving.servers.routers.user_routes import get_default_daily_quota_for_role


@pytest.mark.asyncio
async def test_a_role_without_a_quota_setting_takes_the_free_tiers():
    rt = AsyncMock()
    rt.get_float.return_value = 12.5
    quota = await get_default_daily_quota_for_role("ghost", rt)
    rt.get_float.assert_awaited_once_with("user_daily_quota_free")
    assert quota == Decimal("12.5")
