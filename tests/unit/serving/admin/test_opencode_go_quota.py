"""Unit tests for the built-in OpenCode Go quota fetcher."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from serving.adapters import dynamic_keys
from serving.admin import opencode_go_quota, provider_quotas
from serving.http import AsyncHTTPClient
from serving.servers.registry import _make_adapter

if TYPE_CHECKING:
    from collections.abc import Callable

# The example in OpenCode's docs (https://opencode.ai/docs/go/).
_DOCUMENTED = {
    "usage": {
        "rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-11-21T15:00:00.000Z"},
        "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": "2026-11-23T00:00:00Z"},
        "monthly": {"status": "ok", "percent": 50, "resetsAt": "2026-12-01T00:00:00.000Z"},
    }
}


@pytest.fixture(autouse=True)
def _no_keys_and_no_extension(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(provider_quotas, "_FETCHERS", {})
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    for index in range(1, 21):
        monkeypatch.delenv(f"OPENCODE_GO_API_KEY{index}", raising=False)


@pytest.fixture
async def usage_api(monkeypatch: pytest.MonkeyPatch):
    """Serve the usage endpoint; returns a function that sets its answer."""
    seen: list[dict[str, str]] = []
    answer: dict[str, Callable[[], web.StreamResponse]] = {
        "make": lambda: web.json_response(_DOCUMENTED)
    }

    async def usage(request: web.Request) -> web.StreamResponse:
        seen.append(dict(request.headers))
        return answer["make"]()

    app = web.Application()
    app.router.add_get("/inference/go/v1/usage", usage)
    server = TestServer(app)
    await server.start_server()
    client = AsyncHTTPClient()
    monkeypatch.setattr(AsyncHTTPClient, "_shared", client)
    monkeypatch.setattr(
        opencode_go_quota, "_USAGE_URL", str(server.make_url("/inference/go/v1/usage"))
    )

    def respond(make: Callable[[], web.StreamResponse]) -> None:
        answer["make"] = make

    respond.seen = seen  # type: ignore[attr-defined]
    yield respond
    if client._session is not None:
        await client._session.close()
    await server.close()


async def test_a_card_shows_each_limit(usage_api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-key-0123456789")

    (card,) = await provider_quotas.gather_all()

    assert (card.name, card.display_name, card.ok, card.key_index) == (
        "opencode_go",
        "OpenCode Go",
        True,
        None,
    )
    assert card.key_ref == provider_quotas.key_ref("go-key-0123456789")
    assert "go-key-0123456789" not in card.model_dump_json()
    assert [(u.label, u.used, u.limit, u.unit) for u in card.usages] == [
        ("5-hour", 30, 100, "%"),
        ("Weekly", 100, 100, "%"),
        ("Monthly", 50, 100, "%"),
    ]
    assert card.usages[0].reset_at == datetime(2026, 11, 21, 15, tzinfo=UTC)
    (headers,) = usage_api.seen
    assert headers["Authorization"] == "Bearer go-key-0123456789"
    assert headers["User-Agent"].startswith("hybridinference/")


async def test_each_key_gets_a_card(usage_api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-key-one-0123456")
    monkeypatch.setenv("OPENCODE_GO_API_KEY2", "go-key-two-0123456")
    cards = await provider_quotas.gather_all()
    assert [card.display_name for card in cards] == ["OpenCode Go #1", "OpenCode Go #2"]


async def test_without_a_key_nothing_is_read(usage_api: Any) -> None:
    assert await provider_quotas.gather_all() == []
    assert usage_api.seen == []


@pytest.mark.parametrize(
    ("make", "error"),
    [
        (lambda: web.json_response({}, status=401), "auth_failed"),
        (lambda: web.json_response({}, status=403), "plan_api_disabled"),
        (lambda: web.json_response({}, status=429), "http_429"),
        (lambda: web.Response(status=302, headers={"Location": "/elsewhere"}), "http_502"),
        (lambda: web.Response(text="<html>", content_type="text/html"), "parse_error"),
        (lambda: web.Response(text="{", content_type="application/json"), "parse_error"),
        (lambda: web.json_response([]), "parse_error"),
        (lambda: web.json_response({"usage": {}}), "parse_error"),
    ],
)
async def test_a_failed_read_is_never_zero_usage(
    usage_api: Any, monkeypatch: pytest.MonkeyPatch, make: Any, error: str
) -> None:
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-key-0123456789")
    usage_api(make)
    (card,) = await opencode_go_quota.fetch()
    assert (card.ok, card.error, card.usages) == (False, error, [])


async def test_a_missing_percentage_is_unknown(
    usage_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-key-0123456789")
    usage_api(
        lambda: web.json_response(
            {"usage": {"rolling": {"status": "ok"}, "weekly": {"status": "rate-limited"}}}
        )
    )
    (card,) = await opencode_go_quota.fetch()
    assert [(u.label, u.used, u.reset_at) for u in card.usages] == [
        ("5-hour", None, None),
        ("Weekly", 100, None),
    ]


async def test_a_key_routes_send_elsewhere_is_not_sent_to_opencode(usage_api: Any) -> None:
    adapter = _make_adapter(
        "opencode_go",
        {
            "id": "m",
            "name": "m",
            "provider": "opencode_go",
            "base_url": "https://proxy.example/v1",
            "api_keys": ["proxy-key-0123456789"],
        },
    )
    dynamic_keys.register_adapter_for_provider("opencode_go", adapter)

    (card,) = await opencode_go_quota.fetch()

    assert (card.ok, card.error) == (False, "probe_unavailable")
    assert usage_api.seen == []


async def test_an_extensions_fetcher_replaces_the_built_in_one(
    usage_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-key-0123456789")

    async def fetch(operational_store: Any = None, services: Any = None) -> list[Any]:
        return []

    provider_quotas.register_quota_fetcher("opencode_go", "Ours", fetch)

    spec = provider_quotas.quota_fetcher("opencode_go")
    assert spec is not None and spec.fetch is fetch
    assert await provider_quotas.gather_all() == []
    assert usage_api.seen == []
