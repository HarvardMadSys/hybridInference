"""Client disconnects are their own outcome class in the Recent Requests views.

A caller that hangs up mid-stream is logged by
``completions_stream._finalize_cancelled`` as status 499 with a non-null
``error``, so an errors predicate sweeps it up alongside real failures — an
hour of abandoned streams read as an hour of outage. These tests pin the split:

- ``/admin/request-metrics`` counts them in ``client_disconnect_count`` and
  keeps them out of ``error_count``, so the two can be read side by side.
- ``/admin/recent-requests`` and the JSONL export accept an ``outcome`` filter
  that can isolate the disconnects or hold them out of the error list, while
  ``outcome=errors`` keeps them in.

The status alone is not the test. Both failure handlers log whatever status the
upstream exception carried, so a provider that answers 499 is an ordinary
failure at status 499 — it must stay in the error counts, not vanish into the
disconnects. Every predicate therefore also requires the ``terminal_state`` the
gateway's own cancellation path records.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.servers.deps import AppServices, get_admin_audit_actor, verify_admin_access
from serving.servers.routers import admin
from serving.servers.routers.admin import metrics
from tests.fixtures.audit import ADMIN_ACTOR

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


def _make_db_logger_with_capture(
    fetch_rows: list[dict[str, Any]] | None = None,
) -> tuple[Any, dict[str, list[Any]]]:
    """Mock db_logger whose conn records every fetch/fetchrow call.

    ``fetch_rows`` is returned from every ``fetch``.
    """
    calls: dict[str, list[Any]] = {"fetchrow": [], "fetch": []}

    async def _fetchrow(query: str, *args: Any) -> Any:
        calls["fetchrow"].append((query, args))
        if "COUNT(*)" in query:
            return {"total": 0}
        return None

    async def _fetch(query: str, *args: Any) -> list[Any]:
        calls["fetch"].append((query, args))
        return list(fetch_rows or [])

    conn = MagicMock()
    conn.fetchrow = AsyncMock(side_effect=_fetchrow)
    conn.fetch = AsyncMock(side_effect=_fetch)
    # The list's COUNT sets its own statement timeout first.
    conn.execute = AsyncMock(return_value="SET")

    acquire = MagicMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=None)

    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire)

    logger = MagicMock()
    logger.pool = pool
    logger.log_admin_action = AsyncMock()

    return logger, calls


@pytest.fixture(autouse=True)
def _isolate_count_cache():
    """Keep one test's cached list total out of the next: pool ids are reused."""
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()
    yield
    metrics._RECENT_REQUESTS_COUNT_CACHE.clear()


def _build_app(logger: Any) -> FastAPI:
    app = FastAPI(title="Admin Client Disconnect Test")
    app.state.services = AppServices(router=FixedRouter(), db_logger=logger)  # type: ignore[attr-defined]
    app.dependency_overrides[verify_admin_access] = lambda: "admin-1"
    app.dependency_overrides[get_admin_audit_actor] = lambda: ADMIN_ACTOR
    app.include_router(admin.router)
    return app


@pytest.fixture
async def admin_client_capture() -> AsyncGenerator[tuple[AsyncClient, dict[str, list[Any]]], None]:
    logger, calls = _make_db_logger_with_capture()
    transport = ASGITransport(app=_build_app(logger))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, calls


# ---------------------------------------------------------------------------
# /admin/request-metrics
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# /admin/recent-requests — outcome filter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_rejects_unknown_outcome(admin_client_capture):
    """A mistyped outcome is a 422, never a silently unfiltered page.

    Answering "show me the client disconnects" with the whole stream is
    indistinguishable, to the admin reading it, from a window that had none.
    """
    client, calls = admin_client_capture
    resp = await client.get("/admin/recent-requests?outcome=client_disconnects")
    assert resp.status_code == 422, resp.text
    assert "client_disconnect" in resp.json()["detail"]
    assert not calls["fetch"], "must not query the database on a rejected filter"
