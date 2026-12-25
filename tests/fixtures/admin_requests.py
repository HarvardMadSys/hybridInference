"""Admin's recent-requests views over a fake pool: the app, its client and a log row.

They lived in ``tests/unit/serving/servers/routers/admin/test_admin_recent_requests_source.py``, which other test modules imported. Imported from a
test module, the helpers loaded a second copy of it; from here there is one.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers import admin
from tests.fixtures.audit import ADMIN_ACTOR


def _row(batch_job_id: str | None = None) -> dict[str, Any]:
    """One logged request with every column the list and the export read."""
    return {
        "request_id": "req-1",
        "user_id": "user-1",
        "user_name": "Ada",
        "user_email": "ada@example.com",
        "model_id": "glm-4.6",
        "provider": "zai",
        "timestamp": datetime(2026, 10, 1, tzinfo=UTC),
        "status_code": 200,
        "latency_ms": 1200,
        "ttft_ms": None,
        "stream": False,
        "prompt_tokens": 10,
        "completion_tokens": 20,
        "reasoning_tokens": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
        "total_tokens": 30,
        "cost_usd": None,
        "error": None,
        "user_ip": None,
        "peer_ip": None,
        "ip_source": None,
        "x_forwarded_for": None,
        "user_agent": "hybridinference-batch-worker",
        "referer": None,
        "agent": None,
        "session_id": None,
        "session_id_source": None,
        "request_surface": None,
        "request_type": None,
        "credential_state": None,
        "credential_owner_id": None,
        "terminal_state": None,
        "routewise": None,
        "num_turns": None,
        "num_user_turns": None,
        "num_tool_calls": None,
        "batch_job_id": batch_job_id,
    }


class _Pool:
    """A pool whose connection records every statement and answers ``rows``.

    ``fetch`` answers the page (or a summary's groups: none, for ``rows=()``)
    and ``fetchrow`` the list's total. A user search's own lookup is answered
    with the ids in ``accounts`` and kept in ``lookups``.
    """

    def __init__(
        self, rows: list[dict[str, Any]] | None = None, accounts: tuple[str, ...] = ()
    ) -> None:
        self.rows = list(rows or [])
        self.accounts = accounts
        self.lookups: list[tuple[str, tuple[Any, ...]]] = []
        self.fetches: list[tuple[str, tuple[Any, ...]]] = []
        self.counts: list[tuple[str, tuple[Any, ...]]] = []

        conn = MagicMock()
        conn.fetch = AsyncMock(side_effect=self._fetch)
        conn.fetchrow = AsyncMock(side_effect=self._fetchrow)
        conn.execute = AsyncMock(return_value="OK")
        #: The one connection every ``acquire()`` yields: its ``execute`` calls
        #: are the settings a read ran under.
        self.conn = conn
        acquire = MagicMock()
        acquire.__aenter__ = AsyncMock(return_value=conn)
        acquire.__aexit__ = AsyncMock(return_value=None)
        self.pool = MagicMock()
        self.pool.acquire = MagicMock(return_value=acquire)

    async def _fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM users WHERE" in query:
            self.lookups.append((query, args))
            return [{"id": account} for account in self.accounts]
        self.fetches.append((query, args))
        return list(self.rows)

    async def _fetchrow(self, query: str, *args: Any) -> dict[str, Any]:
        self.counts.append((query, args))
        return {"total": len(self.rows)}

    def statements(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [*self.fetches, *self.counts]


def _app(pool: _Pool, **services: Any) -> FastAPI:
    app = FastAPI(title="Admin request source filter test")
    db_pools = MagicMock(pool=pool.pool)
    services.setdefault("operational_store", AsyncMock())
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=FixedRouter(), db_pools=db_pools, **services
    )
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.include_router(admin.router)
    return app


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
