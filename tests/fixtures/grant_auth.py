"""Grant-authenticated inference: the grant signing secret, a store with just the reads the
grant path makes, and a minted grant token.

They lived in ``tests/unit/serving/test_grant_model_auth.py``, which other test modules
imported. Imported from a test module, the helpers loaded a second copy of it; from here
there is one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from serving.config.settings import get_settings
from serving.grants import mint_grant_token

CUSTOM_QUOTA = 5.0


@pytest.fixture(autouse=True)
def _signing_secret(monkeypatch):
    monkeypatch.setenv("API_KEY_SECRET", "test-api-key-secret")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class FakeStore:
    """Just the four reads the grant path makes, and where a finished request's cost goes."""

    atomic_cost_increments = True

    async def increment_user_costs(self, increments: list[Any]) -> None:
        self.written.extend(increments)

    async def get_user_cost_today_amount(self, user_id: str) -> Decimal:
        return Decimal(str(self.spend))

    def __init__(self) -> None:
        self.written: list[Any] = []
        self.users = {"user_1": {"id": "user_1", "role": "pro", "status": "active"}}
        self.keys: list[dict[str, Any]] = [
            {"id": 1, "user_id": "user_1", "quota_daily_cost_usd": CUSTOM_QUOTA, "role": "pro"}
        ]
        self.spend = 0.0
        self.month_spend = 0.0
        self.month_reads = 0
        self.grant: dict[str, Any] | None = None
        self.fail: str | None = None

    async def get_agent_grant(self, grant_id: str):
        if self.fail == "grant":
            raise RuntimeError("database down")
        if self.grant and self.grant["grant_id"] == grant_id:
            return self.grant
        return None

    async def get_user_by_id(self, user_id: str):
        if self.fail == "user":
            raise RuntimeError("database down")
        return self.users.get(user_id)

    async def get_quota_context_for_user(self, user_id: str):
        if self.fail == "keys":
            raise RuntimeError("database down")
        return [k for k in self.keys if k["user_id"] == user_id]

    async def get_user_cost_today(self, user_id: str) -> float:
        if self.fail == "spend":
            raise RuntimeError("database down")
        return self.spend

    async def get_user_cost_period(self, user_id: str, period: str) -> float:
        assert period == "month"
        self.month_reads += 1
        if self.fail == "month":
            raise RuntimeError("database down")
        return self.month_spend


@pytest.fixture
def store() -> FakeStore:
    fake = FakeStore()
    fake.grant = {
        "grant_id": "agr_1",
        "user_id": "user_1",
        "external_job_id": "job_1",
        "external_attempt_id": "1",
        "allowed_models": ["glm-5.1"],
        # Deliberately still here: a deployment upgraded in place keeps the
        # physical `allowed_mcp` column, so a row read from it carries the key.
        # Nothing on the grant path may notice — which is what this row proves
        # every time it is used, since every case below reads it.
        "allowed_mcp": ["deepwiki"],
        "expires_at": datetime.now(UTC) + timedelta(seconds=300),
        "revoked_at": None,
    }
    return fake


@pytest.fixture
def token() -> str:
    return mint_grant_token("agr_1")
