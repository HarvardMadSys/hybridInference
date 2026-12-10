"""Unit tests for the Qdrant reverse proxy router.

Covers pure helper functions (allowlist, namespace scoping, response filtering),
auth gating, endpoint allowlist enforcement, upstream proxy forwarding, response
de-scoping, structured logging, and what one account may make the shared
instance keep.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, patch
from urllib.parse import quote, urlsplit

import aiohttp
import anyio
import pytest
from fastapi import FastAPI, status
from httpx import ASGITransport, AsyncClient

from serving.servers.deps import AppServices
from serving.servers.routers import qdrant_proxy
from serving.servers.routers.qdrant_proxy import (
    STRICT_MODE,
    _filter_collections_response,
    _is_allowed,
    _normalize_path,
    _rewrite_path,
    _scope_collection,
    _unscope_collection,
    _unscope_collection_info,
    _verify_qdrant_user,
    router,
)
from serving.utils import context as req_ctx
from tests.fixtures.qdrant_upstream import (
    IDE_COLLECTION,
    FakeQdrant,
    qdrant_field,
    qdrant_path,
    serve_over_tcp,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TEST_USER_ID = "user-abc-123"
OTHER_USER_ID = "user-xyz-999"


def _scoped(name: str, uid: str = TEST_USER_ID) -> str:
    """Shortcut for expected scoped name."""
    return _scope_collection(name, uid)


def _listing(own: int, others: int = 5) -> bytes:
    """A collection list: *own* of the test account's collections, *others* of another's."""
    names = [_scoped(f"ws-{i}") for i in range(own)]
    names += [_scoped(f"ws-{i}", OTHER_USER_ID) for i in range(others)]
    return json.dumps({"result": {"collections": [{"name": n} for n in names]}}).encode()


def _owned(upstream: FakeQdrant) -> list[str]:
    """The test account's collections that *upstream* holds."""
    return [n for n in upstream.names() if _unscope_collection(n, TEST_USER_ID) is not None]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _qdrant_settings(monkeypatch):
    """Set Qdrant env vars and clear settings cache."""
    monkeypatch.setenv("QDRANT_BASE_URL", "http://qdrant:6333")
    monkeypatch.setenv("QDRANT_API_KEY", "test-qdrant-key")
    from serving.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _no_remembered_collections():
    """Each test starts with no collection known to carry the strict mode, and no removal pending."""
    qdrant_proxy._bounded_collections.clear()
    qdrant_proxy._unconfirmed_removals.clear()
    yield
    qdrant_proxy._bounded_collections.clear()
    qdrant_proxy._unconfirmed_removals.clear()


@pytest.fixture
def mock_upstream(monkeypatch) -> FakeQdrant:
    """Replace AsyncHTTPClient.shared() with a controllable Qdrant stand-in."""
    from serving.http import AsyncHTTPClient

    mock = FakeQdrant()
    monkeypatch.setattr(AsyncHTTPClient, "shared", classmethod(lambda cls: mock))
    return mock


@pytest.fixture
def qdrant_app(mock_db_logger, mock_upstream) -> FastAPI:
    """Create a FastAPI app with the qdrant_proxy router and fake auth."""

    app = FastAPI(title="Test Qdrant Proxy")
    app.state.services = AppServices(
        router=AsyncMock(),  # not used by qdrant proxy
        db_logger=mock_db_logger,
        operational_store=None,
        log_store=None,
    )

    # Override auth dependency to return a fake authenticated user
    app.dependency_overrides[_verify_qdrant_user] = lambda: {
        "user_id": TEST_USER_ID,
        "authenticated": True,
    }

    app.include_router(router)
    return app


@pytest.fixture
async def client(qdrant_app: FastAPI):
    transport = ASGITransport(app=qdrant_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture
async def over_tcp(monkeypatch, mock_upstream: FakeQdrant) -> FakeQdrant:
    """*mock_upstream* on 127.0.0.1, reached through the gateway's own HTTP client.

    The client requotes the URLs the proxy gives it, as in a deployment, and the
    stand-in reads what came over the wire as Qdrant does.
    """
    from serving.config.settings import get_settings
    from serving.http import AsyncHTTPClient

    http = AsyncHTTPClient()  # one session per test, on this test's loop
    monkeypatch.setattr(AsyncHTTPClient, "shared", classmethod(lambda cls: http))
    async with serve_over_tcp(mock_upstream) as url:
        monkeypatch.setenv("QDRANT_BASE_URL", url)
        get_settings.cache_clear()
        try:
            yield mock_upstream
        finally:
            await http.close()


# ============================================================================
# Category 1 — Pure functions (no app needed)
# ============================================================================


class TestIsAllowed:
    """Tests for the endpoint allowlist."""

    @pytest.mark.parametrize(
        "path",
        [
            "",
            "collections",
            "collections/my_col",
            "collections/my_col/points",
            "collections/my_col/points/search",
            "collections/my_col/points/payload",
            "collections/my_col/index",
        ],
    )
    def test_valid_endpoints(self, path: str):
        assert _is_allowed(path) is True

    @pytest.mark.parametrize(
        "path",
        [
            "snapshots",
            "cluster",
            "aliases",
            "collections/x/snapshots",
            "collections/x/aliases",
        ],
    )
    def test_rejects_admin_paths(self, path: str):
        assert _is_allowed(path) is False

    def test_drops_a_trailing_slash_but_refuses_a_leading_one(self):
        assert _is_allowed("collections/") is True
        # Stripped, "/collections/x" passed here while the rewrite, which saw
        # the raw path, left it unscoped: Qdrant got //collections/x.
        assert _is_allowed("/collections") is False
        assert _is_allowed("/collections/victim") is False


class TestNormalizePath:
    """One normalized path is what the allowlist checks and the rewrite scopes."""

    @pytest.mark.parametrize(
        ("path", "normalized"),
        [
            ("", ""),
            ("/", ""),
            ("collections", "collections"),
            ("collections/", "collections"),
            ("collections/my_col/points/search", "collections/my_col/points/search"),
            ("collections/my col", "collections/my col"),
        ],
    )
    def test_accepts_one_form(self, path: str, normalized: str):
        assert _normalize_path(path) == normalized

    @pytest.mark.parametrize(
        "path",
        [
            "/collections/victim",
            "//collections/victim",
            "collections//victim",
            "collections/victim//",
            "collections/./victim",
            "collections/../victim",
            "collections/x/../../collections/victim",
            "collections/..",
            "collections/x%2F..%2Fvictim",
            "collections/x%2f..%2fvictim",
            "collections/x%5Cvictim",
            "collections/x\\victim",
            "collections/x?y",
            "collections/x#/points",
            # Qdrant decodes a name once more: z%41 is zA there.
            "collections/z%41",
            "collections/z%2541",
            "collections/z%41/points",
            "collections/100%",
        ],
    )
    def test_refuses_a_path_upstream_could_read_differently(self, path: str):
        assert _normalize_path(path) is None
        assert _is_allowed(path) is False


class TestScopeUnscope:
    """Tests for namespace scoping and unscoping."""

    def test_roundtrip(self):
        name = "my_collection"
        scoped = _scope_collection(name, TEST_USER_ID)
        unscoped = _unscope_collection(scoped, TEST_USER_ID)
        assert unscoped == name

    def test_scope_format(self):
        scoped = _scope_collection("test", TEST_USER_ID)
        assert scoped.startswith("fi_")
        parts = scoped.split("_", 2)
        assert len(parts) == 3
        assert len(parts[1]) == 12  # sha256[:12]
        assert parts[2] == "test"

    def test_unscope_wrong_user(self):
        scoped = _scope_collection("test", TEST_USER_ID)
        assert _unscope_collection(scoped, OTHER_USER_ID) is None


class TestRewritePath:
    """Tests for URL path rewriting."""

    @pytest.mark.parametrize(
        ("path", "rewritten"),
        [
            pytest.param("collections/x", f"collections/{_scoped('x')}", id="scopes-collection"),
            pytest.param(
                "collections/x/points/search",
                f"collections/{_scoped('x')}/points/search",
                id="preserves-subresource",
            ),
            pytest.param("collections", "collections", id="list-unchanged"),
        ],
    )
    def test_rewrite_path(self, path: str, rewritten: str):
        assert _rewrite_path(path, TEST_USER_ID) == rewritten


class TestFilterCollectionsResponse:
    """Tests for collection list response filtering."""

    def test_filters_to_user_collections(self):
        body = json.dumps(
            {
                "result": {
                    "collections": [
                        {"name": _scoped("mine")},
                        {"name": _scoped("also_mine")},
                        {"name": _scoped("not_mine", OTHER_USER_ID)},
                    ]
                }
            }
        ).encode()
        result = json.loads(_filter_collections_response(body, TEST_USER_ID))
        names = [c["name"] for c in result["result"]["collections"]]
        assert names == ["mine", "also_mine"]

    def test_empty_when_no_match(self):
        body = json.dumps(
            {
                "result": {
                    "collections": [
                        {"name": _scoped("not_mine", OTHER_USER_ID)},
                    ]
                }
            }
        ).encode()
        result = json.loads(_filter_collections_response(body, TEST_USER_ID))
        assert result["result"]["collections"] == []

    def test_invalid_json_returns_unchanged(self):
        body = b"not json"
        assert _filter_collections_response(body, TEST_USER_ID) == body


class TestUnscopeCollectionInfo:
    """Tests for single-collection info response de-scoping."""

    def test_unscopes_name(self):
        body = json.dumps({"result": {"name": _scoped("my_col")}}).encode()
        result = json.loads(_unscope_collection_info(body, TEST_USER_ID))
        assert result["result"]["name"] == "my_col"


# ============================================================================
# Category 2 — Auth
# ============================================================================


class TestAuth:
    """Auth dependency enforcement."""

    @pytest.mark.asyncio
    async def test_no_auth_returns_401(self, qdrant_app: FastAPI, mock_upstream):
        # Remove the override so real auth runs — but with no headers it should 401
        qdrant_app.dependency_overrides.pop(_verify_qdrant_user, None)
        transport = ASGITransport(app=qdrant_app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get("/v1/qdrant/collections")
            assert resp.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.asyncio
    async def test_the_wrapper_never_takes_the_impersonation_path(self, monkeypatch):
        """A parameter left out of a direct call keeps its truthy ``Header()`` default.

        ``x_on_behalf_of`` missing made every Qdrant call look like an
        ``X-On-Behalf-Of`` request: a WARNING per call and a second spend query.
        """
        from types import SimpleNamespace

        from serving.servers.routers import qdrant_proxy

        verify = AsyncMock(return_value={"user_id": TEST_USER_ID, "authenticated": True})
        monkeypatch.setattr(qdrant_proxy, "verify_api_key", verify)
        services = SimpleNamespace(operational_store=object(), log_store=object())
        request = SimpleNamespace(
            headers={"api-key": "hyi-qdrant-client-key", "x-on-behalf-of": "user-victim"},
            app=SimpleNamespace(state=SimpleNamespace(services=services)),
        )

        assert await _verify_qdrant_user(request) == {
            "user_id": TEST_USER_ID,
            "authenticated": True,
        }

        kwargs = verify.await_args.kwargs
        assert kwargs["x_on_behalf_of"] is None
        assert kwargs["authorization"] == "Bearer hyi-qdrant-client-key"
        assert kwargs["x_api_key"] is None
        assert kwargs["op_store"] is services.operational_store
        assert kwargs["log_store"] is services.log_store

    @pytest.mark.asyncio
    async def test_anonymous_rejected(self, qdrant_app: FastAPI, mock_upstream):
        # Override to return anonymous user
        qdrant_app.dependency_overrides[_verify_qdrant_user] = lambda: {
            "user_id": "anonymous",
            "authenticated": False,
        }
        transport = ASGITransport(app=qdrant_app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get("/v1/qdrant/collections")
            assert resp.status_code == status.HTTP_401_UNAUTHORIZED


# ============================================================================
# Category 3 — Allowlist
# ============================================================================


class TestAllowlist:
    """Endpoint allowlist enforcement via ASGI client."""

    @pytest.mark.asyncio
    async def test_allowed_endpoint_proxied(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(200, b'{"result":{"collections":[]}}')
        resp = await client.get("/v1/qdrant/collections")
        assert resp.status_code == status.HTTP_200_OK

    @pytest.mark.asyncio
    async def test_disallowed_endpoint_403(self, client: AsyncClient):
        resp = await client.get("/v1/qdrant/snapshots")
        assert resp.status_code == status.HTTP_403_FORBIDDEN

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            # A leading slash, typed or encoded: the console's proxy passes
            # %2F through, and the gateway decodes it into the path.
            "/v1/qdrant//collections/victim",
            "/v1/qdrant/%2Fcollections/victim",
            "/v1/qdrant/%2Fcollections/victim/points/search",
            # Encoded once more, a slash survives the gateway's decoding.
            "/v1/qdrant/collections/x%252F..%252Fvictim",
            "/v1/qdrant/collections//victim/points",
        ],
    )
    async def test_a_path_that_would_skip_tenant_scoping_never_reaches_qdrant(
        self, client: AsyncClient, mock_upstream, url: str
    ):
        mock_upstream.set_response(200, b'{"result":{"name":"victim"}}')

        resp = await client.get(url)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert mock_upstream.last_request is None

    @pytest.mark.asyncio
    async def test_the_forwarded_path_is_the_checked_one(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(200, b'{"result":{}}')

        resp = await client.get("/v1/qdrant/collections/my_col/")

        assert resp.status_code == status.HTTP_200_OK
        assert mock_upstream.last_request is not None
        assert mock_upstream.last_request["url"] == (
            f"http://qdrant:6333/collections/{_scoped('my_col')}"
        )


# ============================================================================
# Category 4 — Proxy forwarding
# ============================================================================


class TestProxyForwarding:
    """Upstream request forwarding."""

    @pytest.mark.asyncio
    async def test_forwards_to_upstream(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(200, b'{"result":{}}')
        await client.get("/v1/qdrant/collections/my_col")
        assert mock_upstream.last_request is not None
        url = mock_upstream.last_request["url"]
        assert url.startswith("http://qdrant:6333/collections/")
        assert _scoped("my_col") in url

    @pytest.mark.asyncio
    async def test_injects_qdrant_api_key(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(200, b'{"result":{}}')
        await client.get("/v1/qdrant/collections/my_col")
        assert mock_upstream.last_request is not None
        assert mock_upstream.last_request["headers"]["api-key"] == "test-qdrant-key"

    @pytest.mark.asyncio
    async def test_preserves_a_querys_timeout(self, client: AsyncClient, mock_upstream):
        """A query's ``timeout`` reaches Qdrant as sent; the client's other parameters do not."""
        mock_upstream.set_response(200, b'{"result":[]}')
        mock_upstream.add_collection(_scoped("my_col"), strict_mode=STRICT_MODE)
        await client.post(
            "/v1/qdrant/collections/my_col/points/search?timeout=5&consistency=all",
            json={"vector": [0.1], "limit": 5},
        )
        assert mock_upstream.last_request is not None
        assert urlsplit(mock_upstream.last_request["url"]).query == "timeout=5"

    @pytest.mark.asyncio
    async def test_upstream_4xx_forwarded(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        resp = await client.get("/v1/qdrant/collections/no_exist")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_upstream_401_is_attributed_to_the_upstream(
        self, client: AsyncClient, mock_upstream
    ):
        """A relayed Qdrant 401 means ``QDRANT_API_KEY`` was refused, not the caller's key.

        This route forwards the upstream status verbatim and also raises its own
        401 for an anonymous caller, so without attribution the request log and
        the failed-request rule see one indistinguishable bare 401 and treat both
        as routine client-auth churn — hiding a gateway-credential outage.
        """
        mock_upstream.set_response(401, b'{"status":{"error":"Unauthorized"}}')
        resp = await client.get("/v1/qdrant/collections/x")
        assert resp.status_code == 401
        assert req_ctx.get().get(req_ctx.PROVIDER) == "qdrant"

    @pytest.mark.asyncio
    async def test_successful_relay_is_not_attributed(self, client: AsyncClient, mock_upstream):
        """Attribution is an error-path signal; a 2xx must not carry the label."""
        mock_upstream.set_response(200, b'{"result":{}}')
        resp = await client.get("/v1/qdrant/collections/x")
        assert resp.status_code == 200
        assert req_ctx.get().get(req_ctx.PROVIDER) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(aiohttp.ClientError("connection refused"), id="client-error"),
            pytest.param(TimeoutError("timed out"), id="timeout"),
        ],
    )
    async def test_an_unreachable_upstream_returns_502(
        self, client: AsyncClient, mock_upstream, error: Exception
    ):
        async def _raise(*a, **kw):
            raise error

        mock_upstream.request = _raise
        resp = await client.get("/v1/qdrant/collections/x")
        assert resp.status_code == 502


# ============================================================================
# Category 5 — Namespace in responses
# ============================================================================


class TestNamespaceResponses:
    """Tenant isolation in response payloads."""

    @pytest.mark.asyncio
    async def test_get_collections_filtered(self, client: AsyncClient, mock_upstream):
        body = json.dumps(
            {
                "result": {
                    "collections": [
                        {"name": _scoped("mine")},
                        {"name": _scoped("alien", OTHER_USER_ID)},
                    ]
                }
            }
        ).encode()
        mock_upstream.listing = body
        resp = await client.get("/v1/qdrant/collections")
        data = resp.json()
        names = [c["name"] for c in data["result"]["collections"]]
        assert names == ["mine"]

    @pytest.mark.asyncio
    async def test_get_collection_info_unscoped(self, client: AsyncClient, mock_upstream):
        body = json.dumps({"result": {"name": _scoped("my_col")}}).encode()
        mock_upstream.set_response(200, body)
        resp = await client.get("/v1/qdrant/collections/my_col")
        data = resp.json()
        assert data["result"]["name"] == "my_col"


# ============================================================================
# Category 6 — Structured logging
# ============================================================================


class TestStructuredLogging:
    """Verify structured log messages on different outcomes."""

    @pytest.mark.asyncio
    async def test_log_on_success(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(200, b'{"result":{}}')
        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            await client.get("/v1/qdrant/collections/x")
            mock_logger.info.assert_called_once()
            args, kwargs = mock_logger.info.call_args
            assert args[0] == "qdrant_proxy ok"
            extra = kwargs["extra"]
            assert "latency_ms" in extra
            assert extra["method"] == "GET"
            assert extra["user_id"] == TEST_USER_ID

    @pytest.mark.asyncio
    async def test_log_on_upstream_error(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            await client.get("/v1/qdrant/collections/x")
            mock_logger.warning.assert_called_once()
            args, _ = mock_logger.warning.call_args
            assert args[0] == "qdrant_proxy upstream_error"

    @pytest.mark.asyncio
    async def test_log_on_unreachable(self, client: AsyncClient, mock_upstream):
        async def _raise(*a, **kw):
            raise aiohttp.ClientError("refused")

        mock_upstream.request = _raise
        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            await client.get("/v1/qdrant/collections/x")
            mock_logger.error.assert_called_once()
            args, _ = mock_logger.error.call_args
            assert args[0] == "qdrant_proxy upstream_unreachable"

    @pytest.mark.asyncio
    async def test_log_on_endpoint_blocked(self, client: AsyncClient):
        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            await client.get("/v1/qdrant/snapshots")
            mock_logger.warning.assert_called_once()
            args, _ = mock_logger.warning.call_args
            assert args[0] == "qdrant_proxy endpoint_blocked"


# ============================================================================
# Category 7 — Collections named in the body
# ============================================================================


class TestBodyCollectionScoping:
    """A body that names another collection reaches only the caller's own."""

    @pytest.fixture(autouse=True)
    def _mine(self, mock_upstream):
        """The caller's collection, bounded as the proxy creates one."""
        mock_upstream.add_collection(_scoped("mine"), strict_mode=STRICT_MODE)

    @staticmethod
    def _forwarded(mock_upstream) -> dict:
        assert mock_upstream.last_request is not None
        return json.loads(mock_upstream.last_request["data"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "named",
        [
            "victim_docs",
            # Another tenant's full scoped name, as Qdrant knows it.
            _scope_collection("secret", OTHER_USER_ID),
        ],
    )
    async def test_recommend_lookup_from_is_scoped_to_the_caller(
        self, client: AsyncClient, mock_upstream, named: str
    ):
        mock_upstream.set_response(200, b'{"result":[]}')
        body = {
            "positive": [1],
            "limit": 3,
            "lookup_from": {"collection": named, "vector": "text"},
        }

        resp = await client.post("/v1/qdrant/collections/mine/points/recommend", json=body)

        assert resp.status_code == status.HTTP_200_OK
        forwarded = self._forwarded(mock_upstream)
        assert forwarded["lookup_from"] == {"collection": _scoped(named), "vector": "text"}
        assert forwarded["lookup_from"]["collection"] != named
        assert {k: v for k, v in forwarded.items() if k != "lookup_from"} == {
            "positive": [1],
            "limit": 3,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "source",
        [
            # Another tenant's full scoped name, as Qdrant knows it.
            _scope_collection("secret", OTHER_USER_ID),
            # The caller's own: one small request would copy a whole collection,
            # past every bound on what a request may write.
            "mine",
        ],
    )
    async def test_no_collection_is_created_from_another(
        self, client: AsyncClient, mock_upstream, source: str
    ):
        mock_upstream.set_response(200, b'{"result":true}')
        body = {"vectors": {"size": 4, "distance": "Cosine"}, "init_from": {"collection": source}}

        resp = await client.put("/v1/qdrant/collections/copy", json=body)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert "init_from" in resp.json()["detail"]
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    async def test_a_repeated_key_is_forwarded_once_as_checked(
        self, client: AsyncClient, mock_upstream
    ):
        """Qdrant must read the reference that was scoped, not another copy of it."""
        mock_upstream.set_response(200, b'{"result":[]}')
        raw = (
            b'{"positive":[1],"lookup_from":{"collection":"mine"},'
            b'"lookup\\u005ffrom":{"collection":"victim_docs"}}'
        )

        resp = await client.post(
            "/v1/qdrant/collections/mine/points/recommend",
            content=raw,
            headers={"content-type": "application/json"},
        )

        assert resp.status_code == status.HTTP_200_OK
        forwarded_raw = mock_upstream.last_request["data"]
        assert forwarded_raw.count(b"lookup_from") == 1
        assert json.loads(forwarded_raw)["lookup_from"] == {"collection": _scoped("victim_docs")}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            {"positive": [1]},
            {"positive": [1], "lookup_from": None},
        ],
    )
    async def test_a_recommend_without_a_reference_reads_its_own_collection(
        self, client: AsyncClient, mock_upstream, body: dict
    ):
        mock_upstream.set_response(200, b'{"result":[]}')

        resp = await client.post("/v1/qdrant/collections/mine/points/recommend", json=body)

        assert resp.status_code == status.HTTP_200_OK
        assert self._forwarded(mock_upstream) == body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "raw"),
        [
            ("collections/mine/points/recommend", b'{"lookup_from":"victim_docs"}'),
            # Qdrant reads an array by position: its first element is the collection.
            ("collections/mine/points/recommend", b'{"lookup_from":["victim_docs","text"]}'),
            ("collections/mine/points/recommend", b'{"lookup_from":{"vector":"text"}}'),
            ("collections/mine/points/recommend", b'{"lookup_from":{"collection":7}}'),
            ("collections/mine/points/recommend", b'{"lookup_from":{"collection":["a"]}}'),
            ("collections/mine/points/recommend", b'{"lookup_from":{"collection":""}}'),
            ("collections/mine/points/recommend", b'{"lookup_from":{"collection":".."}}'),
            ("collections/mine/points/recommend", b'{"lookup_from":{"collection":"a/b"}}'),
            ("collections/mine/points/recommend", b"[1, 2]"),
            ("collections/mine/points/recommend", b"not json"),
            ("collections/copy", b'{"init_from":{"collection":null}}'),
            ("collections/copy", b'{"init_from":["victim"]}'),
        ],
    )
    async def test_a_reference_that_cannot_be_scoped_is_refused(
        self, client: AsyncClient, mock_upstream, url: str, raw: bytes
    ):
        method = "PUT" if url == "collections/copy" else "POST"

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.request(
                method,
                f"/v1/qdrant/{url}",
                content=raw,
                headers={"content-type": "application/json"},
            )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert mock_upstream.last_request is None
        assert mock_logger.warning.call_args.args[0] == "qdrant_proxy body_blocked"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "url"),
        [
            ("POST", "collections/mine/points/recommend"),
            ("PUT", "collections/copy"),
            ("PATCH", "collections/copy"),
            ("POST", "collections/mine/points/payload"),
            ("PUT", "collections/mine/points/payload"),
            ("PUT", "collections/mine/index"),
        ],
    )
    async def test_a_body_of_too_many_values_is_refused_before_it_is_parsed(
        self, client: AsyncClient, mock_upstream, monkeypatch, method: str, url: str
    ):
        """These bodies come under the 32 MiB limit point uploads need.

        One of empty objects up to that limit took 1.2 s and 860 MiB to parse.
        """
        from serving.servers.routers import qdrant_proxy

        parsed: list[int] = []

        class _CountingJson:
            def __getattr__(self, name: str) -> Any:
                return getattr(json, name)

            def loads(self, value: Any, *args: Any, **kwargs: Any) -> Any:
                parsed.append(len(value))
                return json.loads(value, *args, **kwargs)

        monkeypatch.setattr(qdrant_proxy, "json", _CountingJson())
        raw = b'{"positive":[1],"pad":[' + b",".join([b"{}"] * 300_000) + b"]}"

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.request(
                method,
                f"/v1/qdrant/{url}",
                content=raw,
                headers={"content-type": "application/json"},
            )

        assert resp.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
        error = resp.json()["detail"]["error"]
        assert (error["type"], error["code"]) == ("request_too_large", 413)
        assert error["message"].startswith("Request body holds too many JSON values")
        assert parsed == []
        assert mock_upstream.last_request is None
        assert mock_logger.warning.call_args.args[0] == "qdrant_proxy body_too_many_values"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "url"),
        [
            ("POST", "collections/mine/points/recommend"),
            ("PUT", "collections/copy"),
            ("POST", "collections/mine/points/payload"),
            ("PUT", "collections/mine/index"),
        ],
    )
    @pytest.mark.parametrize(
        ("raw", "reason"),
        [
            # Few values, but deeper than the JSON decoder goes.
            (b'{"positive":[1],"pad":' + b"[" * 20_000 + b"]" * 20_000 + b"}", "nested too deeply"),
            # A number of more digits than int converts.
            (b'{"positive":[1' + b"1" * 5_000 + b"]}", "must be a JSON object"),
        ],
        ids=["nested", "long-number"],
    )
    async def test_a_body_the_decoder_gives_up_on_is_refused(
        self, client: AsyncClient, mock_upstream, method: str, url: str, raw: bytes, reason: str
    ):
        """Not a 500: the decoder raises RecursionError, or a ValueError of its own."""
        resp = await client.request(
            method,
            f"/v1/qdrant/{url}",
            content=raw,
            headers={"content-type": "application/json"},
        )

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert reason in resp.json()["detail"]
        assert mock_upstream.last_request is None

    @pytest.mark.asyncio
    async def test_a_body_that_names_no_collection_is_forwarded_untouched(
        self, client: AsyncClient, mock_upstream
    ):
        """Search takes no collection in its body: its bytes pass through unparsed."""
        mock_upstream.set_response(200, b'{"result":[]}')
        raw = b'{"vector": [0.1, 0.25], "limit": 5, "filter": {"must": []}}'

        await client.post(
            "/v1/qdrant/collections/mine/points/search",
            content=raw,
            headers={"content-type": "application/json"},
        )

        assert mock_upstream.last_request["data"] == raw


# ============================================================================
# What one account may make the shared instance do
# ============================================================================


class TestTenantLimits:
    """Slots, the response limit, collection options and the collection count."""

    @pytest.mark.asyncio
    async def test_an_account_has_a_bounded_number_of_requests_in_flight(
        self, qdrant_app: FastAPI, mock_upstream, monkeypatch
    ):
        import asyncio

        from serving.servers.routers import qdrant_proxy

        release = asyncio.Event()
        entered = 0
        answer = mock_upstream.request
        mock_upstream.add_collection(_scoped("x"), strict_mode=STRICT_MODE)

        async def stalled(method, url, **kwargs):
            nonlocal entered
            entered += 1
            await release.wait()
            return await answer(method, url, **kwargs)

        monkeypatch.setattr(mock_upstream, "request", stalled)
        limit = qdrant_proxy.MAX_INFLIGHT_PER_USER
        transport = ASGITransport(app=qdrant_app)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            held = [
                asyncio.create_task(c.post("/v1/qdrant/collections/x/points/search", json={}))
                for _ in range(limit)
            ]
            while entered < limit:
                await asyncio.sleep(0.01)
            refused = await c.post("/v1/qdrant/collections/x/points/search", json={})

            # Another account is not affected.
            qdrant_app.dependency_overrides[_verify_qdrant_user] = lambda: {
                "user_id": OTHER_USER_ID,
                "authenticated": True,
            }
            other = asyncio.create_task(c.get("/v1/qdrant/collections/y"))
            while entered < limit + 1:
                await asyncio.sleep(0.01)
            release.set()
            done = await asyncio.gather(*held, other)

        assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert refused.headers["retry-after"] == "1"
        assert {response.status_code for response in done} == {200}
        # Every slot is given back.
        assert qdrant_proxy._inflight == {}

    @pytest.mark.asyncio
    async def test_a_slot_is_given_back_when_the_request_fails(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        from serving.servers.routers import qdrant_proxy

        async def broken(method, url, **kwargs):
            raise aiohttp.ClientConnectionError("down")

        monkeypatch.setattr(mock_upstream, "request", broken)
        for _ in range(qdrant_proxy.MAX_INFLIGHT_PER_USER + 2):
            resp = await client.get("/v1/qdrant/collections/x")
            assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert qdrant_proxy._inflight == {}

    @pytest.mark.asyncio
    async def test_a_response_is_read_up_to_a_much_smaller_limit(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        from serving.http import UpstreamPayloadTooLarge
        from serving.servers.routers import qdrant_proxy

        await client.get("/v1/qdrant/collections/x")
        assert mock_upstream.last_request["max_body_bytes"] == qdrant_proxy.MAX_RESPONSE_BYTES
        assert qdrant_proxy.MAX_RESPONSE_BYTES <= 16 * 1024 * 1024

        async def huge(method, url, **kwargs):
            raise UpstreamPayloadTooLarge("too large")

        monkeypatch.setattr(mock_upstream, "request", huge)
        resp = await client.post("/v1/qdrant/collections/x/points/scroll", json={"limit": 9999})
        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert "fewer points" in resp.text

    @pytest.mark.asyncio
    async def test_options_that_size_the_shared_instance_are_dropped(
        self, client: AsyncClient, mock_upstream
    ):
        body = {
            "vectors": {
                "size": 1024,
                "distance": "Cosine",
                "on_disk": True,
                "quantization_config": {"scalar": {"type": "int8", "always_ram": True}},
                "hnsw_config": {"m": 512},
            },
            "shard_number": 64,
            "sharding_method": "custom",
            "replication_factor": 9,
            "write_consistency_factor": 9,
            "optimizers_config": {"max_optimization_threads": 64},
            "wal_config": {"wal_capacity_mb": 100000},
            "quantization_config": {"binary": {"always_ram": True}},
            "strict_mode_config": {"enabled": False},
            "hnsw_config": {
                "m": 10000,
                "ef_construct": 100000,
                "payload_m": 900,
                "max_indexing_threads": 64,
                "full_scan_threshold": 1,
                "on_disk": True,
            },
            "on_disk_payload": True,
        }
        resp = await client.put("/v1/qdrant/collections/big", json=body)
        assert resp.status_code == status.HTTP_200_OK
        [create] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('big')}")
        sent = json.loads(create["data"])
        assert sent == {
            "vectors": {
                "size": 1024,
                "distance": "Cosine",
                "on_disk": True,
                "hnsw_config": {"m": 64},
            },
            "hnsw_config": {"m": 64, "ef_construct": 512, "payload_m": 64, "on_disk": True},
            "on_disk_payload": True,
            # The proxy's strict mode, in place of the tenant's.
            "strict_mode_config": STRICT_MODE,
        }

    @pytest.mark.asyncio
    async def test_an_ide_indexers_collection_passes_with_only_the_bounds_added(
        self, client: AsyncClient, mock_upstream
    ):
        body = {
            "vectors": {"size": 1536, "distance": "Cosine", "on_disk": True},
            "hnsw_config": {"m": 64, "ef_construct": 512, "on_disk": True},
        }
        resp = await client.put("/v1/qdrant/collections/ws-abc123", json=body)
        assert resp.status_code == status.HTTP_200_OK
        [create] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('ws-abc123')}")
        assert json.loads(create["data"]) == {
            **body,
            "on_disk_payload": True,
            "strict_mode_config": STRICT_MODE,
        }

    @pytest.mark.asyncio
    async def test_an_update_cannot_change_them_either(self, client: AsyncClient, mock_upstream):
        body = {
            "params": {"replication_factor": 5},
            "optimizers_config": {"indexing_threshold": 0},
            "strict_mode_config": {"enabled": False, "max_points_count": 10**12},
            "vectors": {"": {"on_disk": True, "hnsw_config": {"ef_construct": 9000}}},
        }
        resp = await client.patch("/v1/qdrant/collections/mine", json=body)
        assert resp.status_code == status.HTTP_200_OK
        sent = json.loads(mock_upstream.last_request["data"])
        assert sent == {"vectors": {"": {"on_disk": True, "hnsw_config": {"ef_construct": 512}}}}

    @pytest.mark.asyncio
    async def test_the_hnsw_graph_cannot_be_left_out(self, client: AsyncClient, mock_upstream):
        """An m of 0 builds no graph, so that every search reads the whole collection."""
        body = {
            "vectors": {
                "code": {"size": 1024, "distance": "Cosine", "hnsw_config": {"m": 0}},
                "docs": {"size": 384, "distance": "Dot", "hnsw_config": {"m": 8, "payload_m": 0}},
            },
            "hnsw_config": {"m": 0, "payload_m": 16, "ef_construct": 100},
        }

        created = await client.put("/v1/qdrant/collections/flat", json=body)

        assert created.status_code == status.HTTP_200_OK
        [create] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('flat')}")
        sent = json.loads(create["data"])
        assert sent["hnsw_config"] == {"payload_m": 16, "ef_construct": 100, "on_disk": True}
        assert sent["vectors"]["code"]["hnsw_config"] == {}
        assert sent["vectors"]["docs"]["hnsw_config"] == {"m": 8, "payload_m": 0}

        update = {"hnsw_config": {"m": 0}, "vectors": {"code": {"hnsw_config": {"m": 0}}}}
        updated = await client.patch("/v1/qdrant/collections/flat", json=update)

        assert updated.status_code == status.HTTP_200_OK
        assert json.loads(mock_upstream.last_request["data"]) == {
            "hnsw_config": {},
            "vectors": {"code": {"hnsw_config": {}}},
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["m", "payload_m", "ef_construct"])
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(64.0, id="float"),
            pytest.param(1e9, id="large-float"),
            pytest.param("100000", id="text"),
            pytest.param(True, id="boolean"),
            pytest.param([64], id="list"),
        ],
    )
    async def test_an_hnsw_size_that_is_not_a_whole_number_is_refused(
        self, client: AsyncClient, mock_upstream, key: str, value
    ):
        """Only a whole number can be held to its limit: anything else would pass unbounded."""
        hnsw = {key: value}
        vector = {"size": 1024, "distance": "Cosine"}
        bodies = [
            ("PUT", {"vectors": vector, "hnsw_config": hnsw}),
            ("PUT", {"vectors": {**vector, "hnsw_config": hnsw}}),
            ("PUT", {"vectors": {"code": {**vector, "hnsw_config": hnsw}}}),
            ("PATCH", {"hnsw_config": hnsw}),
            ("PATCH", {"vectors": {"": {"hnsw_config": hnsw}}}),
        ]

        for method, body in bodies:
            resp = await client.request(method, "/v1/qdrant/collections/ws-1", json=body)

            assert resp.status_code == status.HTTP_403_FORBIDDEN, (method, body)
            assert resp.json()["detail"] == f"An HNSW graph's {key} must be a whole number"
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["m", "payload_m", "ef_construct"])
    async def test_an_hnsw_size_left_unset_is_dropped(
        self, client: AsyncClient, mock_upstream, key: str
    ):
        """Qdrant reads a null as not given: it is dropped, and the graph keeps what it has."""
        hnsw = {key: None, "on_disk": True}
        vector = {"size": 1024, "distance": "Cosine"}
        # Each body, and where in it the graph's options are.
        cases = [
            ("PUT", {"vectors": vector, "hnsw_config": hnsw}, ["hnsw_config"]),
            ("PUT", {"vectors": {**vector, "hnsw_config": hnsw}}, ["vectors", "hnsw_config"]),
            (
                "PUT",
                {"vectors": {"code": {**vector, "hnsw_config": hnsw}}},
                ["vectors", "code", "hnsw_config"],
            ),
            ("PATCH", {"hnsw_config": hnsw}, ["hnsw_config"]),
            ("PATCH", {"vectors": {"": {"hnsw_config": hnsw}}}, ["vectors", "", "hnsw_config"]),
        ]

        for i, (method, body, where) in enumerate(cases):
            name = f"ws-{i}"
            resp = await client.request(method, f"/v1/qdrant/collections/{name}", json=body)

            assert resp.status_code == status.HTTP_200_OK, (method, body)
            [forwarded] = mock_upstream.requests_to(method, f"/collections/{_scoped(name)}")
            graph = json.loads(forwarded["data"])
            for step in where:
                graph = graph[step]
            assert graph == {"on_disk": True}, (method, body)

    @pytest.mark.asyncio
    async def test_points_are_forwarded_unchanged(self, client: AsyncClient, mock_upstream):
        mock_upstream.add_collection(_scoped("mine"), strict_mode=STRICT_MODE)
        raw = b'{"points":[{"id":1,"vector":[0.1],"payload":{"shard_number":3}}]}'
        await client.put("/v1/qdrant/collections/mine/points", content=raw)
        assert mock_upstream.last_request["data"] == raw

    @pytest.mark.asyncio
    async def test_an_account_keeps_a_bounded_number_of_collections(
        self, client: AsyncClient, mock_upstream
    ):
        from serving.servers.routers import qdrant_proxy

        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = _listing(limit - 1, others=500)
        body = {"vectors": {"size": 4, "distance": "Dot"}}

        created = await client.put("/v1/qdrant/collections/new-one", json=body)
        assert created.status_code == status.HTTP_200_OK

        mock_upstream.listing = _listing(limit)
        mock_upstream.requests.clear()
        refused = await client.put("/v1/qdrant/collections/one-more", json=body)
        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert "at most" in refused.json()["detail"]
        # Only the listing was read: nothing was created.
        assert [r["method"] for r in mock_upstream.requests] == ["GET"]

        # An existing collection is Qdrant's to answer: forwarded, not counted.
        existing = await client.put("/v1/qdrant/collections/ws-3", json=body)
        assert existing.status_code == status.HTTP_409_CONFLICT
        assert mock_upstream.last_request["method"] == "PUT"
        assert mock_upstream.last_request["url"].endswith(f"/collections/{_scoped('ws-3')}")

    @pytest.mark.asyncio
    async def test_a_collection_is_not_created_when_the_count_cannot_be_read(
        self, client: AsyncClient, mock_upstream
    ):
        mock_upstream.listing = b"not json"
        mock_upstream.requests.clear()
        resp = await client.put("/v1/qdrant/collections/x", json={"vectors": {"size": 4}})
        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert [r["method"] for r in mock_upstream.requests] == ["GET"]


# ============================================================================
# What one account may make the shared instance keep
# ============================================================================


class TestCollectionShape:
    """What one point of a collection may hold is bounded before Qdrant sees the request."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            # The largest vector Qdrant takes: 256 KiB of float32 a point.
            pytest.param({"vectors": {"size": 65536, "distance": "Dot"}}, "4096", id="65536-dims"),
            pytest.param({"vectors": {"size": 4097, "distance": "Cosine"}}, "4096", id="4097-dims"),
            pytest.param(
                {"vectors": {"size": "1024", "distance": "Cosine"}},
                "whole number",
                id="text-size",
            ),
            pytest.param(
                {"vectors": {"size": True, "distance": "Cosine"}},
                "whole number",
                id="boolean-size",
            ),
            pytest.param(
                {"vectors": {"size": 0, "distance": "Cosine"}}, "whole number", id="0-dims"
            ),
            pytest.param({"vectors": {"distance": "Cosine"}}, "whole number", id="no-size"),
            # Qdrant reads these as two named vectors, "size" and "distance".
            pytest.param(
                {
                    "vectors": {
                        "size": {"size": 65536, "distance": "Dot"},
                        "distance": {"size": 65536, "distance": "Dot"},
                    }
                },
                "whole number",
                id="vectors-named-size-and-distance",
            ),
            pytest.param(
                {"vectors": {f"v{i}": {"size": 8, "distance": "Dot"} for i in range(5)}},
                "at most 4 named vectors",
                id="5-named-vectors",
            ),
            pytest.param(
                {"vectors": {f"v{i}": {"size": 65536, "distance": "Dot"} for i in range(256)}},
                "at most 4 named vectors",
                id="256-named-vectors",
            ),
            pytest.param(
                {
                    "vectors": {
                        "size": 128,
                        "distance": "Cosine",
                        "multivector_config": {"comparator": "max_sim"},
                    }
                },
                "Multivectors",
                id="multivector",
            ),
            pytest.param(
                {
                    "vectors": {
                        "colbert": {
                            "size": 128,
                            "distance": "Cosine",
                            "multivector_config": {"comparator": "max_sim"},
                        }
                    }
                },
                "Multivectors",
                id="named-multivector",
            ),
            pytest.param(
                {
                    "vectors": {"size": 8, "distance": "Dot"},
                    "sparse_vectors": {"bm25": {"modifier": "idf"}},
                },
                "Sparse vectors",
                id="sparse-vectors",
            ),
            pytest.param({"vectors": [1024]}, "must be an object", id="vectors-not-an-object"),
            pytest.param(
                {"vectors": {"text": 1024}}, "must be an object", id="options-not-an-object"
            ),
        ],
    )
    async def test_a_collection_past_the_bounds_is_never_created(
        self, client: AsyncClient, mock_upstream, body: dict, reason: str
    ):
        resp = await client.put("/v1/qdrant/collections/big", json=body)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert reason in resp.json()["detail"]
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(
                {"vectors": {"": {"multivector_config": {"comparator": "max_sim"}}}},
                id="multivector",
            ),
            pytest.param({"sparse_vectors": {"bm25": {"on_disk": False}}}, id="sparse-vectors"),
            pytest.param(
                {"vectors": {f"v{i}": {"on_disk": True} for i in range(5)}}, id="5-named-vectors"
            ),
            pytest.param({"vectors": {"": 7}}, id="options-not-an-object"),
        ],
    )
    async def test_an_update_is_held_to_the_same_bounds(
        self, client: AsyncClient, mock_upstream, body: dict
    ):
        resp = await client.patch("/v1/qdrant/collections/mine", json=body)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "vectors",
        [
            pytest.param({"size": 4096, "distance": "Cosine"}, id="4096-dims"),
            pytest.param({"size": 3072, "distance": "Cosine"}, id="3072-dims"),
            pytest.param(
                {f"v{i}": {"size": 1024, "distance": "Cosine"} for i in range(4)},
                id="4-named-vectors",
            ),
        ],
    )
    async def test_the_largest_shapes_allowed_are_created(
        self, client: AsyncClient, mock_upstream, vectors: dict
    ):
        resp = await client.put("/v1/qdrant/collections/wide", json={"vectors": vectors})

        assert resp.status_code == status.HTTP_200_OK
        assert _scoped("wide") in mock_upstream.collections


class TestOnDisk:
    """Vectors, their graph and payloads stay on disk, out of the shared instance's memory."""

    @staticmethod
    def _created(mock_upstream, name: str) -> dict:
        [create] = mock_upstream.requests_to("PUT", f"/collections/{_scoped(name)}")
        return json.loads(create["data"])

    @pytest.mark.asyncio
    async def test_a_collection_asking_for_memory_is_created_on_disk(
        self, client: AsyncClient, mock_upstream
    ):
        # Qdrant reads memory over on_disk: "cached" loads the vectors into RAM
        # when it starts, "pinned" keeps the graph there.
        body = {
            "vectors": {"size": 1024, "distance": "Cosine", "on_disk": False, "memory": "cached"},
            "hnsw_config": {"m": 16, "on_disk": False, "memory": "pinned"},
            "on_disk_payload": False,
        }

        resp = await client.put("/v1/qdrant/collections/in-ram", json=body)

        assert resp.status_code == status.HTTP_200_OK
        assert self._created(mock_upstream, "in-ram") == {
            "vectors": {"size": 1024, "distance": "Cosine", "on_disk": True},
            "hnsw_config": {"m": 16, "on_disk": True},
            "on_disk_payload": True,
            "strict_mode_config": STRICT_MODE,
        }

    @pytest.mark.asyncio
    async def test_a_collection_that_does_not_say_is_created_on_disk(
        self, client: AsyncClient, mock_upstream
    ):
        body = {
            "vectors": {
                "code": {"size": 1024, "distance": "Cosine"},
                "docs": {
                    "size": 384,
                    "distance": "Dot",
                    "on_disk": False,
                    "memory": "cached",
                    "hnsw_config": {"m": 32, "on_disk": False},
                },
            }
        }

        resp = await client.put("/v1/qdrant/collections/named", json=body)

        assert resp.status_code == status.HTTP_200_OK
        assert self._created(mock_upstream, "named") == {
            "vectors": {
                "code": {"size": 1024, "distance": "Cosine", "on_disk": True},
                "docs": {
                    "size": 384,
                    "distance": "Dot",
                    "on_disk": True,
                    "hnsw_config": {"m": 32, "on_disk": True},
                },
            },
            "hnsw_config": {"on_disk": True},
            "on_disk_payload": True,
            "strict_mode_config": STRICT_MODE,
        }

    @pytest.mark.asyncio
    async def test_an_update_cannot_move_them_back_into_memory(
        self, client: AsyncClient, mock_upstream
    ):
        body = {
            "vectors": {
                "": {
                    "on_disk": False,
                    "memory": "cached",
                    "hnsw_config": {"on_disk": False, "memory": "pinned"},
                }
            },
            "hnsw_config": {"on_disk": False, "m": 32, "memory": "pinned"},
            "on_disk_payload": False,
            "params": {"on_disk_payload": False},
        }

        resp = await client.patch("/v1/qdrant/collections/mine", json=body)

        assert resp.status_code == status.HTTP_200_OK
        assert json.loads(mock_upstream.last_request["data"]) == {
            "vectors": {"": {"on_disk": True, "hnsw_config": {"on_disk": True}}},
            "hnsw_config": {"on_disk": True, "m": 32},
            "on_disk_payload": True,
        }


#: One vector's options on a create.
_A_VECTOR = {"size": 1024, "distance": "Cosine"}


class TestOptionsThatAreNotObjects:
    """Options Qdrant reads as a struct reach it only as an object.

    Qdrant fills a struct from a JSON array by position: ``[100000, 100000]``
    for an HNSW graph's options is an ``m`` and an ``ef_construct`` of 100,000.
    The proxy holds an object's options to its bounds by name, so options sent
    in any other form would pass those bounds unread.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "graph",
        [
            # An m and an ef_construct of 100,000.
            pytest.param([100000, 100000], id="sizes"),
            # An m of 0, which builds no graph, kept in memory.
            pytest.param([0, None, None, None, False], id="no-graph-in-memory"),
            pytest.param([100000, 100000, 1000000000, 64, False], id="every-option"),
            pytest.param("m=100000", id="text"),
            pytest.param(100000, id="number"),
            pytest.param(True, id="boolean"),
        ],
    )
    async def test_an_hnsw_graph_that_is_not_an_object_is_refused(
        self, client: AsyncClient, mock_upstream, graph
    ):
        """A collection's graph or a vector's, unnamed or named, on a create or an update."""
        bodies = [
            ("PUT", {"vectors": _A_VECTOR, "hnsw_config": graph}),
            ("PUT", {"vectors": {**_A_VECTOR, "hnsw_config": graph}}),
            ("PUT", {"vectors": {"code": {**_A_VECTOR, "hnsw_config": graph}}}),
            ("PATCH", {"hnsw_config": graph}),
            ("PATCH", {"vectors": {"": {"hnsw_config": graph}}}),
            ("PATCH", {"vectors": {"code": {"on_disk": True, "hnsw_config": graph}}}),
            # Qdrant reads an update's vectors by name only: this is a vector
            # named "distance", not the unnamed vector's options.
            ("PATCH", {"vectors": {"distance": {"hnsw_config": graph}}}),
        ]

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            for method, body in bodies:
                resp = await client.request(method, "/v1/qdrant/collections/ws-1", json=body)

                assert resp.status_code == status.HTTP_403_FORBIDDEN, (method, body)
                assert resp.json()["detail"] == (
                    "An HNSW graph's options (hnsw_config) must be an object"
                )

        assert mock_upstream.requests == []
        blocked = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert blocked == ["qdrant_proxy body_blocked"] * len(bodies)

    @pytest.mark.asyncio
    async def test_an_hnsw_graph_left_unset_is_dropped(self, client: AsyncClient, mock_upstream):
        """Qdrant reads a null as not given: the graph keeps what it has, or the collection's."""
        on_disk = {**_A_VECTOR, "on_disk": True}
        # Each body, and what of it Qdrant gets.
        cases = [
            ("PUT", {"vectors": _A_VECTOR, "hnsw_config": None}, {"vectors": on_disk}),
            ("PUT", {"vectors": {**_A_VECTOR, "hnsw_config": None}}, {"vectors": on_disk}),
            (
                "PUT",
                {"vectors": {"code": {**_A_VECTOR, "hnsw_config": None}}},
                {"vectors": {"code": on_disk}},
            ),
            ("PATCH", {"hnsw_config": None}, {}),
            (
                "PATCH",
                {"vectors": {"": {"on_disk": True, "hnsw_config": None}}},
                {"vectors": {"": {"on_disk": True}}},
            ),
        ]
        # What the proxy adds to every create.
        added = {
            "hnsw_config": {"on_disk": True},
            "on_disk_payload": True,
            "strict_mode_config": STRICT_MODE,
        }

        for i, (method, body, sent) in enumerate(cases):
            name = f"ws-{i}"
            resp = await client.request(method, f"/v1/qdrant/collections/{name}", json=body)

            assert resp.status_code == status.HTTP_200_OK, (method, body)
            [forwarded] = mock_upstream.requests_to(method, f"/collections/{_scoped(name)}")
            expected = {**sent, **added} if method == "PUT" else sent
            assert json.loads(forwarded["data"]) == expected, (method, body)

    @pytest.mark.asyncio
    async def test_an_update_is_read_by_vector_name_as_qdrant_reads_it(
        self, client: AsyncClient, mock_upstream
    ):
        """Vectors named "size" and "distance" are bounded as any other vector is."""
        asked = {"on_disk": False, "hnsw_config": {"m": 100000, "ef_construct": 100000}}
        bounded = {"on_disk": True, "hnsw_config": {"m": 64, "ef_construct": 512}}

        resp = await client.patch(
            "/v1/qdrant/collections/ws-1", json={"vectors": {"size": asked, "distance": asked}}
        )

        assert resp.status_code == status.HTTP_200_OK
        assert json.loads(mock_upstream.last_request["data"]) == {
            "vectors": {"size": bounded, "distance": bounded}
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "endpoint", "body", "reason"),
        [
            # A collection's vectors: the unnamed vector's options, by position.
            pytest.param(
                "PUT", "", {"vectors": [1024, "Cosine"]}, "vectors must be an object", id="vectors"
            ),
            pytest.param(
                "PATCH",
                "",
                {"vectors": [{"on_disk": False}]},
                "vectors must be an object",
                id="updated-vectors",
            ),
            pytest.param("PUT", "", {"vectors": None}, "vectors must be an object", id="null"),
            pytest.param(
                "PATCH", "", {"vectors": None}, "vectors must be an object", id="updated-null"
            ),
            # One vector's options.
            pytest.param(
                "PUT",
                "",
                {"vectors": {"code": [1024, "Cosine", [100000, 100000]]}},
                "options must be an object",
                id="vector",
            ),
            pytest.param(
                "PATCH",
                "",
                {"vectors": {"": [[100000, 100000], None, False]}},
                "options must be an object",
                id="updated-vector",
            ),
            pytest.param(
                "PUT",
                "",
                {"vectors": {**_A_VECTOR, "multivector_config": ["max_sim"]}},
                "Multivectors",
                id="multivector",
            ),
            pytest.param(
                "PUT",
                "",
                {"vectors": _A_VECTOR, "sparse_vectors": [{"modifier": "idf"}]},
                "Sparse vectors",
                id="sparse-vectors",
            ),
            # A whole body the proxy reads.
            pytest.param("PUT", "", [[1024, "Cosine"]], "JSON object", id="create"),
            pytest.param("PATCH", "", [{"": {"on_disk": False}}], "JSON object", id="update"),
            pytest.param(
                "POST", "/points/payload", [{"note": "x"}, [1]], "JSON object", id="payload-set"
            ),
            pytest.param(
                "PUT", "/points/payload", [{"note": "x"}, [1]], "JSON object", id="payload-put"
            ),
            pytest.param("PUT", "/index", ["path", "keyword"], "JSON object", id="index"),
            pytest.param(
                "POST", "/points/recommend", [[1], [], None, 10], "JSON object", id="recommend"
            ),
            # Within one.
            pytest.param(
                "POST",
                "/points/payload",
                {"payload": [["note", "x"]], "points": [1]},
                "payload object",
                id="payload",
            ),
            pytest.param(
                "PUT",
                "/index",
                {"field_name": "path", "field_schema": ["keyword", None, False]},
                "field_schema",
                id="index-schema",
            ),
        ],
    )
    async def test_other_options_that_are_not_objects_are_refused(
        self, client: AsyncClient, mock_upstream, method: str, endpoint: str, body, reason: str
    ):
        """What the proxy reads to bound a request must be an object, as it reads it."""
        resp = await client.request(method, f"/v1/qdrant/collections/ws-1{endpoint}", json=body)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert reason in resp.json()["detail"]
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    async def test_options_the_proxy_drops_are_dropped_in_any_form(
        self, client: AsyncClient, mock_upstream
    ):
        """Strict mode, quantization, the optimizer and the write-ahead log, sent as arrays."""
        arrays = {
            "strict_mode_config": [False, 10**12],
            "quantization_config": [["int8", None, True]],
            "optimizers_config": [0.0, 0, 0, None, None, 0],
            "wal_config": [100000],
        }
        vector = {**_A_VECTOR, "quantization_config": [["int8", None, True]]}

        created = await client.put(
            "/v1/qdrant/collections/ws-1", json={"vectors": vector, **arrays}
        )
        updated = await client.patch(
            "/v1/qdrant/collections/ws-1",
            json={"vectors": {"": {"quantization_config": [["int8"]]}}, "params": [9], **arrays},
        )

        assert [created.status_code, updated.status_code] == [200, 200]
        [create] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('ws-1')}")
        assert json.loads(create["data"]) == {
            "vectors": {**_A_VECTOR, "on_disk": True},
            "hnsw_config": {"on_disk": True},
            "on_disk_payload": True,
            "strict_mode_config": STRICT_MODE,
        }
        [update] = mock_upstream.requests_to("PATCH", f"/collections/{_scoped('ws-1')}")
        assert json.loads(update["data"]) == {"vectors": {"": {}}}


class TestStrictMode:
    """Qdrant itself bounds what a collection holds, and the proxy checks that it does."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "asked",
        [
            pytest.param(None, id="none"),
            pytest.param({"enabled": False}, id="disabled"),
            pytest.param(
                {**STRICT_MODE, "max_points_count": 10**12, "upsert_max_batchsize": 10**6},
                id="loosened",
            ),
            # Read by position: disabled, and a limit of 10**12 points.
            pytest.param([False, 10**12], id="array"),
        ],
    )
    async def test_every_collection_is_created_with_the_proxys_strict_mode(
        self, client: AsyncClient, mock_upstream, asked: dict | list | None
    ):
        body = dict(IDE_COLLECTION)
        if asked is not None:
            body["strict_mode_config"] = asked

        resp = await client.put("/v1/qdrant/collections/ws-1", json=body)

        assert resp.status_code == status.HTTP_200_OK
        [create] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('ws-1')}")
        assert json.loads(create["data"])["strict_mode_config"] == STRICT_MODE
        held = mock_upstream.collections[_scoped("ws-1")]["config"]["strict_mode_config"]
        assert held == STRICT_MODE

    @pytest.mark.asyncio
    async def test_a_collection_qdrant_did_not_bound_is_deleted_again(
        self, client: AsyncClient, mock_upstream
    ):
        # A Qdrant too old for strict mode creates the collection without it.
        mock_upstream.applies_strict_mode = False

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert "strict mode" in resp.json()["detail"]
        assert _scoped("ws-1") not in mock_upstream.collections
        assert mock_upstream.requests_to("DELETE", f"/collections/{_scoped('ws-1')}")
        assert mock_logger.error.call_args.args[0] == "qdrant_proxy strict_mode_not_applied"
        assert qdrant_proxy._bounded_collections == set()

    @pytest.mark.asyncio
    async def test_a_collection_from_before_strict_mode_gets_it_on_its_next_write(
        self, client: AsyncClient, mock_upstream
    ):
        name = _scoped("old")
        mock_upstream.add_collection(name)
        points = {"points": [{"id": 1, "vector": [0.1, 0.2]}]}

        first = await client.put("/v1/qdrant/collections/old/points", json=points)

        assert first.status_code == status.HTTP_200_OK
        assert [(r["method"], urlsplit(r["url"]).path) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PATCH", f"/collections/{name}"),
            ("GET", f"/collections/{name}"),
            ("PUT", f"/collections/{name}/points"),
        ]
        assert json.loads(mock_upstream.requests[1]["data"]) == {"strict_mode_config": STRICT_MODE}
        assert mock_upstream.collections[name]["config"]["strict_mode_config"] == STRICT_MODE

        # Checked once in this process: the next write goes straight to Qdrant.
        mock_upstream.requests.clear()
        again = await client.put("/v1/qdrant/collections/old/points", json=points)
        assert again.status_code == status.HTTP_200_OK
        assert [r["method"] for r in mock_upstream.requests] == ["PUT"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("endpoint", "body"),
        [
            ("points/search", {"vector": [0.1, 0.2], "limit": 5, "params": {"exact": True}}),
            ("points/scroll", {"limit": 100_000, "with_vector": True}),
            ("points/recommend", {"positive": [1], "limit": 5}),
            ("points/count", {"exact": True}),
            ("points", {"ids": [1, 2]}),
        ],
    )
    async def test_a_collection_from_before_strict_mode_gets_it_on_its_next_query(
        self, client: AsyncClient, mock_upstream, endpoint: str, body: dict
    ):
        """A tenant who only searches an old collection is held to strict mode too."""
        name = _scoped("old")
        mock_upstream.add_collection(name)

        first = await client.post(f"/v1/qdrant/collections/old/{endpoint}", json=body)

        assert first.status_code == status.HTTP_200_OK
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PATCH", f"/collections/{name}"),
            ("GET", f"/collections/{name}"),
            ("POST", f"/collections/{name}/{endpoint}"),
        ]
        assert mock_upstream.collections[name]["config"]["strict_mode_config"] == STRICT_MODE

        mock_upstream.requests.clear()
        again = await client.post(f"/v1/qdrant/collections/old/{endpoint}", json=body)
        assert again.status_code == status.HTTP_200_OK
        assert [r["method"] for r in mock_upstream.requests] == ["POST"]

    @pytest.mark.asyncio
    async def test_limits_an_operator_tightened_are_kept(self, client: AsyncClient, mock_upstream):
        name = _scoped("tight")
        mock_upstream.add_collection(
            name,
            strict_mode={
                "enabled": True,
                "max_points_count": 10,
                "upsert_max_batchsize": 8,
                "search_allow_exact": True,
            },
        )

        resp = await client.put("/v1/qdrant/collections/tight/points", json={"points": []})

        assert resp.status_code == status.HTTP_200_OK
        [patched] = mock_upstream.requests_to("PATCH", f"/collections/{name}")
        tighter = ("enabled", "max_points_count", "upsert_max_batchsize")
        assert json.loads(patched["data"]) == {
            "strict_mode_config": {k: v for k, v in STRICT_MODE.items() if k not in tighter}
        }
        assert mock_upstream.collections[name]["config"]["strict_mode_config"] == {
            **STRICT_MODE,
            "max_points_count": 10,
            "upsert_max_batchsize": 8,
        }

    @pytest.mark.asyncio
    async def test_a_collection_already_as_tight_is_left_as_it_is(
        self, client: AsyncClient, mock_upstream
    ):
        mock_upstream.add_collection(
            _scoped("tight"), strict_mode={**STRICT_MODE, "max_points_count": 10}
        )

        resp = await client.put("/v1/qdrant/collections/tight/points", json={"points": []})

        assert resp.status_code == status.HTTP_200_OK
        assert [r["method"] for r in mock_upstream.requests] == ["GET", "PUT"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "held",
        [
            pytest.param(None, id="none"),
            # What Qdrant reports as anything but an object bounds nothing.
            pytest.param(list(STRICT_MODE.values()), id="array"),
        ],
    )
    @pytest.mark.parametrize(
        ("method", "endpoint", "body"),
        [
            ("PUT", "points", {"points": [{"id": 1, "vector": [0.1, 0.2]}]}),
            ("POST", "points/payload", {"payload": {"note": "x"}, "points": [1]}),
            ("PUT", "points/payload", {"payload": {"note": "x"}, "points": [1]}),
        ],
    )
    async def test_a_write_to_a_collection_qdrant_cannot_bound_is_refused(
        self,
        client: AsyncClient,
        mock_upstream,
        method: str,
        endpoint: str,
        body: dict,
        held: list | None,
    ):
        name = _scoped("old")
        mock_upstream.add_collection(name)
        if held is not None:
            mock_upstream.collections[name]["config"]["strict_mode_config"] = held
        mock_upstream.applies_strict_mode = False

        resp = await client.request(method, f"/v1/qdrant/collections/old/{endpoint}", json=body)

        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert "strict mode" in resp.json()["detail"]
        assert mock_upstream.requests_to(method, f"/collections/{name}/{endpoint}") == []

    @pytest.mark.asyncio
    async def test_such_a_collection_cannot_be_queried_but_can_be_emptied(
        self, client: AsyncClient, mock_upstream
    ):
        name = _scoped("old")
        mock_upstream.add_collection(name)
        mock_upstream.applies_strict_mode = False
        mock_upstream.set_response(200, b'{"result":[]}')

        search = await client.post(
            "/v1/qdrant/collections/old/points/search",
            json={"vector": [0.1, 0.2], "limit": 5, "params": {"exact": True}},
        )
        assert search.status_code == status.HTTP_502_BAD_GATEWAY
        assert "strict mode" in search.json()["detail"]
        assert mock_upstream.requests_to("POST", f"/collections/{name}/points/search") == []

        info = await client.get("/v1/qdrant/collections/old")
        removed = await client.post(
            "/v1/qdrant/collections/old/points/delete", json={"points": [1]}
        )
        dropped = await client.delete("/v1/qdrant/collections/old")

        assert [info.status_code, removed.status_code, dropped.status_code] == [200, 200, 200]
        assert name not in mock_upstream.collections


class TestCollectionCount:
    """An account keeps at most its share of collections, however its creates race."""

    @pytest.mark.asyncio
    async def test_parallel_creates_cannot_pass_the_share(self, client: AsyncClient, mock_upstream):
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        burst = qdrant_proxy.MAX_INFLIGHT_PER_USER
        mock_upstream.listing = _listing(limit - 1, others=50)
        # Qdrant takes a while to create a collection, so every create of the
        # burst would count the account's collections before the first exists.
        mock_upstream.create_delay = 0.01

        responses = await asyncio.gather(
            *(
                client.put(f"/v1/qdrant/collections/burst-{i}", json=IDE_COLLECTION)
                for i in range(burst)
            )
        )

        assert sorted(r.status_code for r in responses) == [200] + [403] * (burst - 1)
        assert len(_owned(mock_upstream)) == limit
        # Nothing is left behind: no lock, no slot.
        assert qdrant_proxy._account_locks == {}
        assert qdrant_proxy._inflight == {}

    @pytest.mark.asyncio
    async def test_a_create_racing_in_another_process_is_not_kept_past_the_share(
        self, client: AsyncClient, mock_upstream
    ):
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = _listing(limit - 1)
        theirs = _scoped("from-another-process")

        # Another gateway process (a deploy's handoff, a second replica)
        # creates one for the same account while this create is under way.
        def other_process(name: str) -> None:
            mock_upstream.add_collection(theirs, strict_mode=STRICT_MODE)

        mock_upstream.while_creating = other_process

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/mine", json=IDE_COLLECTION)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert "at most" in resp.json()["detail"]
        assert _scoped("mine") not in mock_upstream.names()
        assert mock_upstream.requests_to("DELETE", f"/collections/{_scoped('mine')}")
        assert theirs in mock_upstream.names()
        assert len(_owned(mock_upstream)) == limit
        assert mock_logger.warning.call_args.args[0] == "qdrant_proxy collection_over_limit"

    @pytest.mark.asyncio
    async def test_a_create_cut_short_is_not_kept(self, mock_upstream, monkeypatch):
        """Cancelled after Qdrant made it, before it was checked, the collection goes again."""

        async def cancelled(*args, **kwargs):
            raise asyncio.CancelledError

        monkeypatch.setattr(qdrant_proxy, "_collection_info", cancelled)
        base_url = "http://qdrant:6333"
        name = _scoped("ws-1")

        async def send():
            return await mock_upstream.request(
                "PUT", f"{base_url}/collections/{name}", data=json.dumps(IDE_COLLECTION).encode()
            )

        with pytest.raises(asyncio.CancelledError):
            await qdrant_proxy._create_collection(
                mock_upstream, base_url, {}, name, TEST_USER_ID, "request-1", send
            )

        assert name not in mock_upstream.collections
        assert qdrant_proxy._account_locks == {}

    @pytest.mark.asyncio
    async def test_a_create_cut_short_by_the_request_deadline_is_not_kept(
        self, mock_upstream, monkeypatch
    ):
        """The deadline cancels every await left in the request; the delete still runs."""
        answer = mock_upstream.request

        async def over_the_network(method, url, **kwargs):
            # A round trip: the request's task waits on it, where a cancellation lands.
            await asyncio.sleep(0.01)
            return await answer(method, url, **kwargs)

        async def never_answers(*args, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(mock_upstream, "request", over_the_network)
        monkeypatch.setattr(qdrant_proxy, "_collection_info", never_answers)
        base_url = "http://qdrant:6333"
        name = _scoped("ws-1")

        async def send():
            return await mock_upstream.request(
                "PUT", f"{base_url}/collections/{name}", data=json.dumps(IDE_COLLECTION).encode()
            )

        # As TimeoutMiddleware bounds a request: an anyio deadline, which keeps
        # cancelling until the request leaves its scope.
        with anyio.move_on_after(0.1) as deadline:
            await qdrant_proxy._create_collection(
                mock_upstream, base_url, {}, name, TEST_USER_ID, "request-1", send
            )

        assert deadline.cancelled_caught
        assert mock_upstream.requests_to("DELETE", f"/collections/{name}")
        assert name not in mock_upstream.collections
        assert qdrant_proxy._account_locks == {}

    @pytest.mark.asyncio
    async def test_a_create_cut_short_while_qdrant_makes_it_is_not_kept(self, mock_upstream):
        """Qdrant has made the collection, but its answer comes after the deadline."""
        base_url = "http://qdrant:6333"
        name = _scoped("ws-1")

        async def send():
            await mock_upstream.request(
                "PUT", f"{base_url}/collections/{name}", data=json.dumps(IDE_COLLECTION).encode()
            )
            await asyncio.Event().wait()

        with anyio.move_on_after(0.1) as deadline:
            await qdrant_proxy._create_collection(
                mock_upstream, base_url, {}, name, TEST_USER_ID, "request-1", send
            )

        assert deadline.cancelled_caught
        assert mock_upstream.requests_to("DELETE", f"/collections/{name}")
        assert name not in mock_upstream.collections
        assert qdrant_proxy._account_locks == {}

    @pytest.mark.asyncio
    async def test_a_collection_the_account_keeps_is_not_deleted_for_a_create_cut_short(
        self, mock_upstream
    ):
        base_url = "http://qdrant:6333"
        name = _scoped("ws-1")
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE)

        async def send():
            await asyncio.Event().wait()

        with anyio.move_on_after(0.05) as deadline:
            await qdrant_proxy._create_collection(
                mock_upstream, base_url, {}, name, TEST_USER_ID, "request-1", send
            )

        assert deadline.cancelled_caught
        assert name in mock_upstream.collections
        assert mock_upstream.requests_to("DELETE", f"/collections/{name}") == []

    @pytest.mark.asyncio
    async def test_a_create_of_a_name_the_account_had_is_counted_too(
        self, client: AsyncClient, mock_upstream
    ):
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        for i in range(limit):
            mock_upstream.add_collection(_scoped(f"ws-{i}"), strict_mode=STRICT_MODE)
        theirs = _scoped("from-another-process")

        # Before Qdrant takes this create of a name the account keeps, another
        # request of the account deletes that collection and another gateway
        # process creates one for it: the create now makes a collection.
        def meanwhile(name: str) -> None:
            del mock_upstream.collections[name]
            mock_upstream.add_collection(theirs, strict_mode=STRICT_MODE)

        mock_upstream.while_creating = meanwhile

        resp = await client.put("/v1/qdrant/collections/ws-0", json=IDE_COLLECTION)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert _scoped("ws-0") not in mock_upstream.collections
        assert theirs in mock_upstream.collections
        assert len(_owned(mock_upstream)) == limit


class _Unconfirmed(NamedTuple):
    """What the client gets for a create Qdrant did not confirm: a status, and words of its body."""

    status: int
    says: str


def _unconfirmed_outcomes(mock_logger) -> list[str]:
    """What the proxy logged it did with each create Qdrant did not confirm."""
    return [
        call.kwargs["extra"]["outcome"]
        for call in mock_logger.info.call_args_list
        if call.args[0] == "qdrant_proxy unconfirmed_create"
    ]


#: What the proxy logs of a delete of its own that Qdrant did not confirm.
_REMOVAL_LINES = ("qdrant_proxy unconfirmed_delete", "qdrant_proxy collection_not_removed")

#: The same, for a drop of a payload index.
_DROP_LINES = ("qdrant_proxy unconfirmed_index_drop", "qdrant_proxy payload_index_not_removed")


def _removals(mock_logger, lines: tuple[str, ...] = _REMOVAL_LINES) -> list[tuple[str, str]]:
    """The level and line of each delete (or drop) the proxy logged as unconfirmed or failed."""
    return [
        (level, call.args[0])
        for level in ("info", "warning", "error")
        for call in getattr(mock_logger, level).call_args_list
        if call.args[0] in lines
    ]


def _never_sent(why: str) -> aiohttp.ClientError:
    """What aiohttp raises for a request it never sent: no connection made, or none came in time."""
    if why == "no-connection":
        no_connection = SimpleNamespace(host="qdrant", port=6333, ssl=True)
        return aiohttp.ClientConnectorError(no_connection, ConnectionRefusedError(111, "no"))
    return aiohttp.ConnectionTimeoutError("Connection timeout to host http://qdrant:6333")


class TestUnconfirmedCreates:
    """A create Qdrant answered with an error, or not in time, may have been made all the same.

    A distributed Qdrant answers a create whose commit it stopped waiting for
    with a 500, and applies it from its log all the same; an answer can also
    come after the proxy stopped waiting. Either way the collection is checked
    as after a 200, or deleted when it is not there yet: Qdrant may still be
    applying the create, and applies the delete after it. The client gets
    Qdrant's error, or a 502 for none.
    """

    @pytest.fixture(params=["server-error", "no-answer"])
    def unconfirmed(self, request, monkeypatch, mock_upstream) -> _Unconfirmed:
        """Qdrant makes the collection but answers its create with a 500, or too late."""
        if request.param == "server-error":
            mock_upstream.create_status = 500
            return _Unconfirmed(500, "consensus operation commit failed")
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_TIMEOUT_S", 0.05)
        mock_upstream.create_answer_delay = 5
        return _Unconfirmed(502, "Qdrant backend unavailable")

    @pytest.mark.asyncio
    async def test_a_collection_made_within_the_share_is_checked_and_kept(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        name = _scoped("ws-1")

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        # Read back and counted again, as after a 200.
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections"),
            ("PUT", f"/collections/{name}"),
            ("GET", f"/collections/{name}"),
            ("GET", "/collections"),
        ]
        assert mock_upstream.collections[name]["config"]["strict_mode_config"] == STRICT_MODE
        assert _unconfirmed_outcomes(mock_logger) == ["kept"]

        # Known to be bounded: the next upsert goes straight to it.
        mock_upstream.requests.clear()
        points = {"points": [{"id": 1, "vector": [0.015625] * 1024}]}
        upsert = await client.put("/v1/qdrant/collections/ws-1/points", json=points)
        assert upsert.status_code == status.HTTP_200_OK
        assert [r["method"] for r in mock_upstream.requests] == ["PUT"]

    @pytest.mark.asyncio
    async def test_a_collection_made_past_the_share_is_deleted_again(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = _listing(limit - 1)
        theirs = _scoped("from-another-process")

        # Another gateway process creates one for the account meanwhile.
        def other_process(name: str) -> None:
            mock_upstream.add_collection(theirs, strict_mode=STRICT_MODE)

        mock_upstream.while_creating = other_process

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/mine", json=IDE_COLLECTION)

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert _scoped("mine") not in mock_upstream.names()
        assert mock_upstream.requests_to("DELETE", f"/collections/{_scoped('mine')}")
        assert theirs in mock_upstream.names()
        assert len(_owned(mock_upstream)) == limit
        warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert "qdrant_proxy collection_over_limit" in warnings
        assert _unconfirmed_outcomes(mock_logger) == ["deleted: cannot be kept"]

    @pytest.mark.asyncio
    async def test_a_collection_qdrant_did_not_bound_is_deleted_again(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        mock_upstream.applies_strict_mode = False

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert _scoped("ws-1") not in mock_upstream.collections
        assert mock_upstream.requests_to("DELETE", f"/collections/{_scoped('ws-1')}")
        errors = [call.args[0] for call in mock_logger.error.call_args_list]
        assert "qdrant_proxy strict_mode_not_applied" in errors
        assert qdrant_proxy._bounded_collections == set()
        assert _unconfirmed_outcomes(mock_logger) == ["deleted: cannot be kept"]

    @pytest.mark.asyncio
    async def test_a_collection_that_cannot_be_read_back_is_deleted_again(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        answer = mock_upstream.request
        name = _scoped("ws-1")

        async def unreadable(method, url, **kwargs):
            if method == "GET" and qdrant_path(url) == ["collections", name]:
                raise aiohttp.ClientConnectionError("down")
            return await answer(method, url, **kwargs)

        monkeypatch.setattr(mock_upstream, "request", unreadable)

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert name not in mock_upstream.collections
        assert _unconfirmed_outcomes(mock_logger) == ["deleted: cannot be read"]

    @pytest.mark.asyncio
    async def test_a_collection_not_there_is_deleted_all_the_same(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        """Qdrant may still be applying the create: it applies the delete after it."""
        mock_upstream.applies_creates = False
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        name = _scoped("ws-1")

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections"),
            ("PUT", f"/collections/{name}"),
            ("GET", f"/collections/{name}"),
            ("DELETE", f"/collections/{name}"),
        ]
        assert _unconfirmed_outcomes(mock_logger) == ["deleted: not there yet"]
        # Qdrant's 404 for a delete of nothing is no failure.
        assert _removals(mock_logger) == []

    @pytest.mark.asyncio
    async def test_creates_qdrant_applies_after_the_check_are_deleted_too(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        """Qdrant is slow: the account's creates are applied only after the proxy looked for them.

        Each create is counted while none of the others is there, so each is
        let through at the account's last free place. Each is deleted all the
        same, and Qdrant applies each delete after its create, even one the
        proxy stopped waiting for: the account ends where it started.
        """
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = _listing(limit - 1)
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_TIMEOUT_S", 0.05)
        names = [_scoped(f"late-{i}") for i in range(3)]

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            async with mock_upstream.busy():
                responses = [
                    await client.put(f"/v1/qdrant/collections/late-{i}", json=IDE_COLLECTION)
                    for i in range(len(names))
                ]
                assert not set(names) & set(mock_upstream.collections)
        await mock_upstream.settled()

        assert [r.status_code for r in responses] == [unconfirmed.status] * len(names)
        assert len(_owned(mock_upstream)) == limit - 1
        for name in names:
            path = f"/collections/{name}"
            sent = [r["method"] for r in mock_upstream.requests if r["path"] == path]
            assert sent == ["PUT", "GET", "DELETE"]
        # Each delete went unanswered in time and was applied after: logged as
        # one Qdrant may still apply, not as one that failed.
        assert _removals(mock_logger) == [("warning", "qdrant_proxy unconfirmed_delete")] * 3

    @pytest.mark.asyncio
    async def test_a_collection_the_account_keeps_is_left_alone(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        """An error does not say that the collection there is a new one: it is the account's."""
        name = _scoped("ws-1")
        # Made before strict mode: a check would find it unbounded.
        mock_upstream.add_collection(name)

        resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert name in mock_upstream.collections
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections"),
            ("PUT", f"/collections/{name}"),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("name", "refused"),
        [
            pytest.param("ws-1", status.HTTP_409_CONFLICT, id="exists"),
            pytest.param("ws:1", status.HTTP_422_UNPROCESSABLE_CONTENT, id="invalid-name"),
            pytest.param("ws-1", status.HTTP_403_FORBIDDEN, id="forbidden"),
        ],
    )
    async def test_a_create_qdrant_refused_is_answered_as_it_is(
        self, client: AsyncClient, mock_upstream, name: str, refused: int
    ):
        """A 4xx means nothing was made: Qdrant's answer, and no request of the proxy's own."""
        scoped = _scoped(name)
        if refused == status.HTTP_409_CONFLICT:
            mock_upstream.add_collection(scoped, strict_mode=STRICT_MODE)
        if refused == status.HTTP_403_FORBIDDEN:
            mock_upstream.create_status = refused

        resp = await client.put(
            f"/v1/qdrant/collections/{quote(name, safe='')}", json=IDE_COLLECTION
        )
        await mock_upstream.settled()

        assert resp.status_code == refused
        assert scoped in resp.json()["status"]["error"]
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections"),
            ("PUT", f"/collections/{scoped}"),
        ]
        assert (scoped in mock_upstream.collections) is (refused == status.HTTP_409_CONFLICT)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("why", ["no-connection", "no-connection-in-time"])
    async def test_a_create_qdrant_never_got_is_not_checked(
        self, client: AsyncClient, mock_upstream, monkeypatch, why: str
    ):
        """A create never sent made nothing: no read, no delete, nothing to remember."""
        answer = mock_upstream.request

        async def unsent(method, url, **kwargs):
            if method == "PUT":
                raise _never_sent(why)
            return await answer(method, url, **kwargs)

        monkeypatch.setattr(mock_upstream, "request", unsent)

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections")
        ]
        assert _unconfirmed_outcomes(mock_logger) == []
        assert _removals(mock_logger) == []
        assert qdrant_proxy._unconfirmed_removals == {}

    @pytest.mark.asyncio
    async def test_over_the_wire_a_create_answered_too_late_is_checked_and_kept(
        self, client: AsyncClient, over_tcp: FakeQdrant, monkeypatch
    ):
        """The gateway's own HTTP client gives up on the create; Qdrant has made it meanwhile."""
        from serving.config.settings import get_settings

        # Wide margins, for a loaded runner: each request the proxy makes of its
        # own has a second to be answered, and the create's answer comes a
        # second after the proxy stopped waiting for it.
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_TIMEOUT_S", 1.0)
        over_tcp.create_answer_delay = 2.0
        workspace = "my workspace ü+1"
        name = _scoped(workspace)

        resp = await client.put(
            f"/v1/qdrant/collections/{quote(workspace, safe='')}", json=IDE_COLLECTION
        )

        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert over_tcp.collections[name]["config"]["strict_mode_config"] == STRICT_MODE
        assert [(r["method"], r["path"]) for r in over_tcp.requests] == [
            ("GET", "/collections"),
            ("PUT", f"/collections/{name}"),
            ("GET", f"/collections/{name}"),
            ("GET", "/collections"),
        ]
        assert qdrant_proxy._bounded_collections == {
            qdrant_proxy._collection_url(get_settings().qdrant_base_url, name)
        }


class TestRemovals:
    """A collection the proxy cannot keep is deleted, and the delete logged by what Qdrant answered.

    A delete Qdrant refused, or never got, leaves the collection in place
    (``collection_not_removed``). One it did not answer in time, or answered
    with a 5xx, may still be applied, as a distributed Qdrant applies a delete
    whose commit it stopped waiting for (``unconfirmed_delete``).
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "logged", "stays"),
        [
            pytest.param("deleted", [], False, id="deleted"),
            pytest.param(
                "server-error",
                [("warning", "qdrant_proxy unconfirmed_delete")],
                False,
                id="server-error",
            ),
            pytest.param(
                "no-answer", [("warning", "qdrant_proxy unconfirmed_delete")], False, id="no-answer"
            ),
            pytest.param(
                "refused", [("error", "qdrant_proxy collection_not_removed")], True, id="refused"
            ),
            pytest.param(
                "not-sent", [("error", "qdrant_proxy collection_not_removed")], True, id="not-sent"
            ),
        ],
    )
    async def test_a_delete_is_logged_by_what_qdrant_answered(
        self,
        client: AsyncClient,
        mock_upstream,
        monkeypatch,
        answer: str,
        logged: list[tuple[str, str]],
        stays: bool,
    ):
        # A Qdrant too old for strict mode makes the collection without it, so
        # the proxy deletes it again.
        mock_upstream.applies_strict_mode = False
        name = _scoped("ws-1")
        answered = mock_upstream.request
        taken: list[asyncio.Future] = []

        async def delete(method, url, **kwargs):
            if method == "DELETE" and answer == "not-sent":
                no_connection = SimpleNamespace(host="qdrant", port=6333, ssl=True)
                raise aiohttp.ClientConnectorError(no_connection, ConnectionRefusedError(111, "no"))
            if method == "DELETE" and answer == "no-answer":
                # Qdrant takes the delete; its answer comes after the proxy stopped waiting.
                taken.append(asyncio.ensure_future(answered(method, url, **kwargs)))
                raise TimeoutError
            return await answered(method, url, **kwargs)

        monkeypatch.setattr(mock_upstream, "request", delete)
        mock_upstream.delete_status = {"server-error": 500, "refused": 403}.get(answer, 200)

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)
        await asyncio.gather(*taken)
        await mock_upstream.settled()

        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert "strict mode" in resp.json()["detail"]
        reached = mock_upstream.requests_to("DELETE", f"/collections/{name}")
        assert len(reached) == (0 if answer == "not-sent" else 1)
        assert _removals(mock_logger) == logged
        assert (name in mock_upstream.collections) is stays

    @pytest.mark.asyncio
    @pytest.mark.parametrize("what", ["collection", "index"])
    async def test_a_removal_that_found_no_connection_in_time_was_never_sent(
        self, over_tcp: FakeQdrant, monkeypatch, what: str
    ):
        """The gateway's own HTTP client has no connection free: Qdrant never gets the delete.

        Waiting for a connection is bounded apart from the whole request
        (``_UPSTREAM_CONNECT_TIMEOUT_S``), so the delete fails as one never
        sent, and is logged as not done, not as one Qdrant may still apply.
        """
        import serving.http
        from serving.config.settings import get_settings
        from serving.http import AsyncHTTPClient

        # One connection in the pool, held by a request Qdrant is slow to answer.
        monkeypatch.setattr(serving.http, "upstream_connection_limit", lambda: 1)
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_CONNECT_TIMEOUT_S", 0.1)
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_TIMEOUT_S", 5)
        name = _scoped("ws-1")
        over_tcp.add_collection(
            name, strict_mode=STRICT_MODE, payload_schema={"path": {"data_type": "keyword"}}
        )
        base_url = get_settings().qdrant_base_url
        http = AsyncHTTPClient.shared()
        taken, answered = asyncio.Event(), asyncio.Event()
        answer = over_tcp.request

        async def slow(method, url, **kwargs):
            if url.endswith("/slow"):
                taken.set()
                await answered.wait()
            return await answer(method, url, **kwargs)

        monkeypatch.setattr(over_tcp, "request", slow)
        holder = asyncio.create_task(http.request("GET", f"{base_url}/slow"))
        await taken.wait()
        try:
            with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
                if what == "collection":
                    await qdrant_proxy._delete_collection(
                        http, base_url, {}, name, TEST_USER_ID, "request-1"
                    )
                else:
                    await qdrant_proxy._drop_index(
                        http, base_url, {}, name, "path", TEST_USER_ID, "request-1"
                    )
        finally:
            answered.set()
            await holder

        lines = _REMOVAL_LINES if what == "collection" else _DROP_LINES
        assert _removals(mock_logger, lines) == [("error", lines[1])]
        assert mock_logger.error.call_args.kwargs["extra"]["upstream_status"] == 0
        assert [r["method"] for r in over_tcp.requests] == ["GET"]
        assert "path" in over_tcp.collections[name]["payload_schema"]
        assert qdrant_proxy._unconfirmed_removals == {}


class TestNamesStillBeingRemoved:
    """A name the proxy is still deleting is not one the account keeps, until Qdrant says so.

    While Qdrant is slow, the proxy deletes again what a create may have made
    and it cannot keep, or that is not there yet, and Qdrant may answer the
    delete with a 500, or not in time, and apply it later. Until then the
    collection can still be read, and a create of its name, which Qdrant
    applies after the delete, makes it again. Taken for a create of a name the
    account keeps, such a create went unchecked and uncounted, and an account
    went past its share by as many names as it started while Qdrant was slow.
    The process now remembers each delete Qdrant has not confirmed, counts a
    create of that name as one of a new name, and after any answer but a
    refusal or a success deletes again, unread, what it may make. The same
    holds for a payload index and its drop.
    """

    @pytest.fixture(params=["server-error", "no-answer"])
    def unconfirmed(self, request, monkeypatch, mock_upstream) -> _Unconfirmed:
        """Qdrant answers each create with a 500, or too late, and each delete with a 500."""
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        mock_upstream.delete_status = 500
        if request.param == "server-error":
            mock_upstream.create_status = 500
            mock_upstream.index_status = 500
            return _Unconfirmed(500, "consensus operation commit failed")
        # Held back, a create is not applied, and so not answered, in time.
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_TIMEOUT_S", 0.05)
        return _Unconfirmed(502, "Qdrant backend unavailable")

    @staticmethod
    def _held(monkeypatch, upstream: FakeQdrant, attr: str) -> dict[str, asyncio.Event]:
        """Hold each removal the stand-in applies with *attr* until the event for its name is set.

        The name is the collection's for a delete, the field's for a drop; a
        removal of a name with no event is applied in turn, as before.
        """
        gates: dict[str, asyncio.Event] = {}
        apply = getattr(upstream, attr)

        async def held(*args):
            gate = gates.get(args[-1])
            if gate is not None:
                await gate.wait()
            return await apply(*args)

        monkeypatch.setattr(upstream, attr, held)
        return gates

    @staticmethod
    def _slowed(monkeypatch, upstream: FakeQdrant, attr: str, seconds: float) -> None:
        """Make the stand-in take *seconds* over each change it applies with *attr*, in turn."""
        apply = getattr(upstream, attr)

        async def slow(*args):
            await asyncio.sleep(seconds)
            return await apply(*args)

        monkeypatch.setattr(upstream, attr, slow)

    @staticmethod
    async def _until(predicate) -> None:
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.001)

    @staticmethod
    def _sent(upstream: FakeQdrant, path: str) -> list[str]:
        """The methods of the requests made to *path*, as Qdrant reads it, in order."""
        return [r["method"] for r in upstream.requests if r["path"] == path]

    @staticmethod
    async def _index(client: AsyncClient, field: str):
        return await client.put(
            "/v1/qdrant/collections/mine/index",
            json={"field_name": field, "field_schema": "keyword"},
        )

    @pytest.mark.asyncio
    async def test_a_collection_made_again_while_its_delete_waits_is_deleted_again(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        """The account creates each name again as soon as it shows, before its delete is applied."""
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = _listing(limit - 1)
        gates = self._held(monkeypatch, mock_upstream, "_delete")
        names = {n: _scoped(n) for n in ("a", "b")}
        for name in names.values():
            gates[name] = asyncio.Event()

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            async with mock_upstream.busy():
                # Not there yet when the proxy looks: each is deleted again, and
                # Qdrant applies the delete after the create.
                first = [
                    await client.put(f"/v1/qdrant/collections/{n}", json=IDE_COLLECTION)
                    for n in names
                ]
            again = []
            for n, name in names.items():
                # Qdrant has made it, and its delete is next.
                await self._until(lambda name=name: name in mock_upstream.collections)
                again.append(await client.put(f"/v1/qdrant/collections/{n}", json=IDE_COLLECTION))
                gates[name].set()
            await mock_upstream.settled()

        assert [r.status_code for r in (*first, *again)] == [unconfirmed.status] * 4
        assert all(unconfirmed.says in r.text for r in again)
        # Each create of a name being deleted was counted, and deleted again
        # unread: the account ends where it started.
        assert len(_owned(mock_upstream)) == limit - 1
        for name in names.values():
            sent = self._sent(mock_upstream, f"/collections/{name}")
            assert sent == ["PUT", "GET", "DELETE", "PUT", "DELETE"]
        assert (
            _unconfirmed_outcomes(mock_logger)
            == ["deleted: not there yet"] * 2 + ["deleted: still being deleted"] * 2
        )
        assert _removals(mock_logger) == [("warning", "qdrant_proxy unconfirmed_delete")] * 4

    @pytest.mark.asyncio
    async def test_an_index_made_again_while_its_drop_waits_is_dropped_again(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        limit = qdrant_proxy.MAX_PAYLOAD_INDEXES
        name = _scoped("mine")
        indexed = {f"f{i}": {"data_type": "keyword"} for i in range(limit - 1)}
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE, payload_schema=indexed)
        schema = mock_upstream.collections[name]["payload_schema"]
        gates = self._held(monkeypatch, mock_upstream, "_apply_drop")
        fields = ["x", "y"]
        for field in fields:
            gates[field] = asyncio.Event()

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            async with mock_upstream.busy():
                first = [await self._index(client, field) for field in fields]
            again = []
            for field in fields:
                await self._until(lambda field=field: field in schema)
                again.append(await self._index(client, field))
                gates[field].set()
            await mock_upstream.settled()

        assert [r.status_code for r in (*first, *again)] == [unconfirmed.status] * 4
        assert set(schema) == set(indexed)
        for field in fields:
            sent = self._sent(mock_upstream, f"/collections/{name}/index/{field}")
            assert sent == ["DELETE", "DELETE"]
        assert (
            _index_outcomes(mock_logger)
            == ["dropped: not there yet"] * 2 + ["dropped: still being dropped"] * 2
        )
        assert (
            _removals(mock_logger, _DROP_LINES)
            == [("warning", "qdrant_proxy unconfirmed_index_drop")] * 4
        )

    @pytest.mark.asyncio
    async def test_collections_made_again_as_soon_as_they_show_end_where_they_started(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        """Nothing but creates and reads, while Qdrant takes a while over each change."""
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = _listing(limit - 1)
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        mock_upstream.create_status = mock_upstream.delete_status = 500
        mock_upstream.create_delay = 0.1
        self._slowed(monkeypatch, mock_upstream, "_delete", 0.1)
        names = ["a", "b", "c"]

        first = [
            (await client.put(f"/v1/qdrant/collections/{n}", json=IDE_COLLECTION)).status_code
            for n in names
        ]
        pending, again = set(names), []
        async with asyncio.timeout(10):
            while pending:
                listed = (await client.get("/v1/qdrant/collections")).json()["result"]
                for n in sorted(pending & {c["name"] for c in listed["collections"]}):
                    created = await client.put(f"/v1/qdrant/collections/{n}", json=IDE_COLLECTION)
                    again.append(created.status_code)
                    pending.discard(n)
                await asyncio.sleep(0.005)
        await mock_upstream.settled()

        assert first == again == [500] * len(names)
        assert len(_owned(mock_upstream)) == limit - 1

    @pytest.mark.asyncio
    async def test_indexes_made_again_as_soon_as_they_show_end_where_they_started(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        """Nothing but index creates and reads, while Qdrant takes a while over each change."""
        limit = qdrant_proxy.MAX_PAYLOAD_INDEXES
        name = _scoped("mine")
        indexed = {f"f{i}": {"data_type": "keyword"} for i in range(limit - 1)}
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE, payload_schema=indexed)
        mock_upstream.index_status = mock_upstream.delete_status = 500
        self._slowed(monkeypatch, mock_upstream, "_apply_index", 0.1)
        self._slowed(monkeypatch, mock_upstream, "_apply_drop", 0.1)
        fields = ["x", "y", "z"]

        first = [(await self._index(client, field)).status_code for field in fields]
        pending, again = set(fields), []
        async with asyncio.timeout(10):
            while pending:
                info = (await client.get("/v1/qdrant/collections/mine")).json()["result"]
                for field in sorted(pending & set(info["payload_schema"])):
                    again.append((await self._index(client, field)).status_code)
                    pending.discard(field)
                await asyncio.sleep(0.005)
        await mock_upstream.settled()

        assert first == again == [500] * len(fields)
        assert set(mock_upstream.collections[name]["payload_schema"]) == set(indexed)

    @pytest.mark.asyncio
    async def test_a_field_started_under_another_spelling_cannot_pass_the_share(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        """As above, but each field is started under a spelling Qdrant reads as that field.

        Were such a spelling taken, Qdrant would index the field, the proxy
        would remember its drop under the spelling, and a create of the field
        as Qdrant names it, sent as soon as it shows, would be taken for one of
        a field indexed already: let past the share, never read back, and
        applied after the drop.
        """
        limit = qdrant_proxy.MAX_PAYLOAD_INDEXES
        name = _scoped("mine")
        indexed = {f"f{i}": {"data_type": "keyword"} for i in range(limit - 1)}
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE, payload_schema=indexed)
        schema = mock_upstream.collections[name]["payload_schema"]
        mock_upstream.index_status = mock_upstream.delete_status = 500
        self._slowed(monkeypatch, mock_upstream, "_apply_index", 0.1)
        self._slowed(monkeypatch, mock_upstream, "_apply_drop", 0.1)
        spellings = {"x": '"x"', "y": '"y"', "z[1]": "z[01]"}

        first = [(await self._index(client, spelled)).status_code for spelled in spellings.values()]
        again = []
        for field in spellings:
            # As soon as it shows, or once Qdrant has nothing left to apply.
            await self._until(lambda field=field: field in schema or not mock_upstream._applying)
            again.append((await self._index(client, field)).status_code)
        await mock_upstream.settled()

        assert first == [status.HTTP_403_FORBIDDEN] * len(spellings)
        assert again == [500] * len(spellings)
        assert set(schema) == set(indexed)

    @pytest.mark.asyncio
    async def test_a_name_being_deleted_is_counted_as_a_new_one(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        """At a full share the create of it is refused, though Qdrant still shows the collection."""
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = _listing(limit - 1)
        name = _scoped("a")
        gates = self._held(monkeypatch, mock_upstream, "_delete")
        gates[name] = asyncio.Event()
        async with mock_upstream.busy():
            await client.put("/v1/qdrant/collections/a", json=IDE_COLLECTION)
        await self._until(lambda: name in mock_upstream.collections)
        # Meanwhile another gateway process takes the account's last place.
        mock_upstream.add_collection(_scoped("theirs"), strict_mode=STRICT_MODE)
        mock_upstream.requests.clear()

        resp = await client.put("/v1/qdrant/collections/a", json=IDE_COLLECTION)
        gates[name].set()
        await mock_upstream.settled()

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert "Collection limit reached" in resp.json()["detail"]
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections")
        ]
        assert name not in mock_upstream.collections
        assert len(_owned(mock_upstream)) == limit

    @pytest.mark.asyncio
    async def test_a_field_being_dropped_is_counted_as_a_new_one(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        """At a full share the index create is refused, though Qdrant still shows the index."""
        limit = qdrant_proxy.MAX_PAYLOAD_INDEXES
        name = _scoped("mine")
        indexed = {f"f{i}": {"data_type": "keyword"} for i in range(limit - 1)}
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE, payload_schema=indexed)
        schema = mock_upstream.collections[name]["payload_schema"]
        gates = self._held(monkeypatch, mock_upstream, "_apply_drop")
        gates["x"] = asyncio.Event()
        async with mock_upstream.busy():
            await self._index(client, "x")
        await self._until(lambda: "x" in schema)
        # Meanwhile another gateway process takes the collection's last place.
        schema["theirs"] = {"data_type": "keyword"}
        mock_upstream.requests.clear()

        resp = await self._index(client, "x")
        gates["x"].set()
        await mock_upstream.settled()

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert f"at most {limit} payload indexes" in resp.json()["detail"]
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}")
        ]
        assert set(schema) == {*indexed, "theirs"}

    @pytest.mark.asyncio
    async def test_a_create_qdrant_confirms_ends_the_wait(self, client: AsyncClient, mock_upstream):
        """A 200 says Qdrant applied the create, and so the delete sent before it."""
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        mock_upstream.create_status = mock_upstream.delete_status = 500
        name = _scoped("ws-1")
        url = qdrant_proxy._collection_url("http://qdrant:6333", name)
        async with mock_upstream.busy():
            failed = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)
        await mock_upstream.settled()
        assert failed.status_code == 500
        assert qdrant_proxy._unconfirmed_removals == {TEST_USER_ID: {url}}

        # Qdrant is quick again: the create is counted and checked as a new one.
        mock_upstream.create_status = mock_upstream.delete_status = 200
        mock_upstream.requests.clear()
        created = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)

        assert created.status_code == status.HTTP_200_OK
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections"),
            ("PUT", f"/collections/{name}"),
            ("GET", f"/collections/{name}"),
            ("GET", "/collections"),
        ]
        assert name in mock_upstream.collections
        assert qdrant_proxy._unconfirmed_removals == {}

        # The account's own collection from now on: an error for it says nothing new.
        mock_upstream.create_status = 500
        mock_upstream.requests.clear()
        again = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)
        await mock_upstream.settled()
        assert again.status_code == 500
        assert name in mock_upstream.collections
        assert [r["method"] for r in mock_upstream.requests] == ["GET", "PUT"]

    @pytest.mark.asyncio
    async def test_an_index_create_qdrant_confirms_ends_the_wait(
        self, client: AsyncClient, mock_upstream
    ):
        name = _scoped("mine")
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE)
        mock_upstream.index_status = mock_upstream.delete_status = 500
        url = qdrant_proxy._index_url("http://qdrant:6333", name, "path")
        async with mock_upstream.busy():
            failed = await self._index(client, "path")
        await mock_upstream.settled()
        assert failed.status_code == 500
        assert qdrant_proxy._unconfirmed_removals == {TEST_USER_ID: {url}}

        mock_upstream.index_status = 200
        mock_upstream.requests.clear()
        created = await self._index(client, "path")

        assert created.status_code == status.HTTP_200_OK
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PUT", f"/collections/{name}/index"),
            ("GET", f"/collections/{name}"),
        ]
        assert "path" in mock_upstream.collections[name]["payload_schema"]
        assert qdrant_proxy._unconfirmed_removals == {}

    @pytest.mark.asyncio
    async def test_a_delete_the_account_sends_does_not_end_the_wait(
        self, client: AsyncClient, mock_upstream
    ):
        """It does not wait its turn with the account's creates: Qdrant may apply it first.

        A create of the collection that Qdrant confirms ends the wait, for the
        collection's indexes as well.
        """
        name = _scoped("mine")
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE)
        mock_upstream.index_status = mock_upstream.delete_status = 500
        url = qdrant_proxy._index_url("http://qdrant:6333", name, "path")
        async with mock_upstream.busy():
            failed = await self._index(client, "path")
        await mock_upstream.settled()
        assert failed.status_code == 500
        assert qdrant_proxy._unconfirmed_removals == {TEST_USER_ID: {url}}

        mock_upstream.delete_status = 200
        deleted = await client.delete("/v1/qdrant/collections/mine")
        await mock_upstream.settled()
        assert deleted.status_code == status.HTTP_200_OK
        assert name not in mock_upstream.collections
        assert qdrant_proxy._unconfirmed_removals == {TEST_USER_ID: {url}}

        created = await client.put("/v1/qdrant/collections/mine", json=IDE_COLLECTION)
        assert created.status_code == status.HTTP_200_OK
        assert qdrant_proxy._unconfirmed_removals == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "remembered", "stays"),
        [
            pytest.param(200, False, False, id="deleted"),
            pytest.param(500, True, False, id="server-error"),
            # Refused: Qdrant does not apply it, and may yet apply the first.
            pytest.param(403, True, True, id="refused"),
        ],
    )
    async def test_a_later_delete_is_remembered_by_what_qdrant_answered(
        self,
        client: AsyncClient,
        mock_upstream,
        answer: int,
        remembered: bool,
        stays: bool,
    ):
        """A delete Qdrant confirms was applied after every one sent before it."""
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        mock_upstream.create_status = mock_upstream.delete_status = 500
        name = _scoped("ws-1")
        async with mock_upstream.busy():
            await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)
        await mock_upstream.settled()
        mock_upstream.delete_status = answer

        resp = await client.put("/v1/qdrant/collections/ws-1", json=IDE_COLLECTION)
        await mock_upstream.settled()

        assert resp.status_code == 500
        assert mock_upstream.requests_to("DELETE", f"/collections/{name}")[1:]
        url = qdrant_proxy._collection_url("http://qdrant:6333", name)
        assert qdrant_proxy._removing(TEST_USER_ID, url) is remembered
        assert (name in mock_upstream.collections) is stays

    @pytest.mark.asyncio
    async def test_a_drop_after_an_index_create_cut_short_is_remembered_too(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        """The drop shielded from the request's deadline is remembered as any other."""
        base_url = "http://qdrant:6333"
        name = _scoped("mine")
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE)
        mock_upstream.delete_status = 500
        schema = mock_upstream.collections[name]["payload_schema"]
        gates = self._held(monkeypatch, mock_upstream, "_apply_drop")
        gates["path"] = asyncio.Event()
        index = {"field_name": "path", "field_schema": {"type": "keyword", "on_disk": True}}

        async def send():
            await mock_upstream.request(
                "PUT", f"{base_url}/collections/{name}/index", data=json.dumps(index).encode()
            )
            await asyncio.Event().wait()

        async with mock_upstream.busy():
            with anyio.move_on_after(0.1) as deadline:
                await qdrant_proxy._create_payload_index(
                    mock_upstream, base_url, {}, name, "path", TEST_USER_ID, "request-1", send
                )
        assert deadline.cancelled_caught
        # Qdrant has indexed the field, and its drop is next: the account
        # creates the index again.
        await self._until(lambda: "path" in schema)
        mock_upstream.index_status = 500
        again = await client.put("/v1/qdrant/collections/mine/index", json=index)
        gates["path"].set()
        await mock_upstream.settled()

        assert again.status_code == 500
        assert "path" not in schema
        assert len(mock_upstream.requests_to("DELETE", f"/collections/{name}/index/path")) == 2

    @pytest.mark.asyncio
    async def test_an_account_with_too_many_removals_pending_makes_no_new_name(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        monkeypatch.setattr(qdrant_proxy, "MAX_UNCONFIRMED_REMOVALS_PER_USER", 2)
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        mock_upstream.create_status = mock_upstream.delete_status = 500
        mock_upstream.applies_creates = False
        for n in ("a", "b"):
            failed = await client.put(f"/v1/qdrant/collections/{n}", json=IDE_COLLECTION)
            assert failed.status_code == 500
        mock_upstream.requests.clear()

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            refused = [
                await client.put("/v1/qdrant/collections/c", json=IDE_COLLECTION),
                await client.put(
                    "/v1/qdrant/collections/a/index",
                    json={"field_name": "path", "field_schema": "keyword"},
                ),
            ]

        assert [r.status_code for r in refused] == [503, 503]
        # Waiting is not what ends it, so no Retry-After says it is.
        assert all("retry-after" not in r.headers for r in refused)
        detail = refused[0].json()["detail"]
        assert "removal of 2 of this account's" in detail
        assert "Waiting does not lead to that, nor does deleting them" in detail
        assert "creating one of them again can" in detail
        # Counted, and nothing more asked of Qdrant.
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", "/collections"),
            ("GET", f"/collections/{_scoped('a')}"),
        ]
        warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert warnings.count("qdrant_proxy unconfirmed_removal_limit") == 2

        # Qdrant applies every delete, but the process has asked it nothing it
        # could confirm them by: the account still makes no new name.
        await mock_upstream.settled()
        still = await client.put("/v1/qdrant/collections/c", json=IDE_COLLECTION)
        assert still.status_code == 503

        # A name being deleted may still be created: once Qdrant confirms it,
        # the process forgets that delete, and the account makes new names.
        mock_upstream.create_status = 200
        mock_upstream.applies_creates = True
        made = await client.put("/v1/qdrant/collections/a", json=IDE_COLLECTION)
        assert made.status_code == status.HTTP_200_OK
        made = await client.put("/v1/qdrant/collections/c", json=IDE_COLLECTION)
        assert made.status_code == status.HTTP_200_OK
        assert {_scoped("a"), _scoped("c")} <= set(mock_upstream.collections)
        url = qdrant_proxy._collection_url("http://qdrant:6333", _scoped("b"))
        assert qdrant_proxy._unconfirmed_removals == {TEST_USER_ID: {url}}


class TestCollectionNames:
    """Qdrant acts on the collection the proxy checked and counted, whatever its name."""

    #: Names as the proxy reads them once the gateway has decoded the path (sent
    #: as z%25252541, z%252541 and z%2541). Qdrant decoded each once more and
    #: made z%2541, z%41 and zA: from the second on, the proxy read the name of
    #: the collection the one before had made, and let the create through
    #: uncounted.
    ESCAPED = ("z%252541", "z%2541", "z%41")

    @pytest.mark.parametrize(
        "name", ["ws-1", "my col", "z%41", "z%2541", "100%", "x%2fy", "a+b;c=d@e:f!", "ü"]
    )
    def test_qdrant_reads_the_name_the_proxy_checked(self, name: str):
        scoped = _scoped(name)
        base_url = "http://qdrant:6333"

        assert qdrant_path(qdrant_proxy._collection_url(base_url, scoped)) == [
            "collections",
            scoped,
        ]
        path = f"collections/{scoped}/points/search"
        assert qdrant_path(f"{base_url}/{qdrant_proxy._quoted(path)}") == path.split("/")

    @pytest.mark.asyncio
    async def test_an_escape_in_a_name_cannot_pass_the_share(
        self, client: AsyncClient, mock_upstream
    ):
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        for i in range(limit - 1):
            mock_upstream.add_collection(_scoped(f"ws-{i}"), strict_mode=STRICT_MODE)

        escaped = [
            await client.put(f"/v1/qdrant/collections/{quote(name, safe='')}", json=IDE_COLLECTION)
            for name in self.ESCAPED
        ]
        assert [r.status_code for r in escaped] == [status.HTTP_403_FORBIDDEN] * 3
        assert mock_upstream.requests == []

        created = await client.put("/v1/qdrant/collections/zA", json=IDE_COLLECTION)
        one_more = await client.put("/v1/qdrant/collections/plain", json=IDE_COLLECTION)

        assert created.status_code == status.HTTP_200_OK
        assert one_more.status_code == status.HTTP_403_FORBIDDEN
        assert len(_owned(mock_upstream)) == limit

    @pytest.mark.asyncio
    async def test_were_an_escape_let_through_qdrant_would_make_what_was_counted(
        self, client: AsyncClient, mock_upstream, monkeypatch
    ):
        """Each defence holds alone: Qdrant gets each name encoded, so it reads the one counted."""
        monkeypatch.setattr(qdrant_proxy, "_AMBIGUOUS_PATH_PARTS", ("\\", "?", "#"))
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        for i in range(limit - 1):
            mock_upstream.add_collection(_scoped(f"ws-{i}"), strict_mode=STRICT_MODE)

        responses = [
            await client.put(f"/v1/qdrant/collections/{quote(name, safe='')}", json=IDE_COLLECTION)
            for name in self.ESCAPED
        ]

        assert [r.status_code for r in responses] == [200, 403, 403]
        assert len(_owned(mock_upstream)) == limit
        assert _scoped(self.ESCAPED[0]) in mock_upstream.collections

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "refused", [True, False], ids=["escapes-refused", "escapes-let-through"]
    )
    async def test_over_the_wire_an_escape_cannot_pass_the_share(
        self, client: AsyncClient, over_tcp: FakeQdrant, monkeypatch, refused: bool
    ):
        if not refused:
            monkeypatch.setattr(qdrant_proxy, "_AMBIGUOUS_PATH_PARTS", ("\\", "?", "#"))
        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        for i in range(limit - 1):
            over_tcp.add_collection(_scoped(f"ws-{i}"), strict_mode=STRICT_MODE)

        responses = [
            await client.put(f"/v1/qdrant/collections/{quote(name, safe='')}", json=IDE_COLLECTION)
            for name in (*self.ESCAPED, "zA", "plain")
        ]

        expected = [403, 403, 403, 200, 403] if refused else [200, 403, 403, 403, 403]
        assert [r.status_code for r in responses] == expected
        assert len(_owned(over_tcp)) == limit

    @pytest.mark.asyncio
    async def test_over_the_wire_a_name_reaches_qdrant_as_checked(
        self, client: AsyncClient, over_tcp: FakeQdrant
    ):
        workspace = "my workspace ü+1"
        name = _scoped(workspace)
        url = f"/v1/qdrant/collections/{quote(workspace, safe='')}"

        created = await client.put(url, json=IDE_COLLECTION)
        assert created.status_code == status.HTTP_200_OK, created.text
        assert over_tcp.collections[name]["config"]["strict_mode_config"] == STRICT_MODE
        remembered = set(qdrant_proxy._bounded_collections)

        points = {"points": [{"id": 1, "vector": [0.015625] * 1024}]}
        over_tcp.requests.clear()
        assert (await client.put(f"{url}/points", json=points)).status_code == 200
        # Known to be bounded: the upsert goes straight to the collection made.
        assert [(r["method"], r["path"]) for r in over_tcp.requests] == [
            ("PUT", f"/collections/{name}/points")
        ]

        info = await client.get(url)
        assert info.json()["result"]["config"]["strict_mode_config"] == STRICT_MODE
        listed = await client.get("/v1/qdrant/collections")
        assert [c["name"] for c in listed.json()["result"]["collections"]] == [workspace]

        assert (await client.delete(url)).status_code == 200
        assert name not in over_tcp.collections
        assert remembered and not remembered & qdrant_proxy._bounded_collections


class TestMethodAllowlist:
    """Each endpoint takes the methods clients use with it, and no other."""

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("", "GET"),
            ("collections", "GET"),
            ("collections/x", "GET"),
            ("collections/x", "PUT"),
            ("collections/x", "PATCH"),
            ("collections/x", "DELETE"),
            ("collections/x/points", "POST"),
            ("collections/x/points", "PUT"),
            ("collections/x/points/search", "POST"),
            ("collections/x/points/scroll", "POST"),
            ("collections/x/points/recommend", "POST"),
            ("collections/x/points/count", "POST"),
            ("collections/x/points/delete", "POST"),
            ("collections/x/points/payload", "POST"),
            ("collections/x/points/payload", "PUT"),
            ("collections/x/index", "PUT"),
        ],
    )
    def test_the_methods_clients_use_are_allowed(self, path: str, method: str):
        assert _is_allowed(path, method) is True

    @pytest.mark.parametrize(
        ("path", "method"),
        [
            ("", "POST"),
            ("collections", "POST"),
            ("collections", "DELETE"),
            ("collections/x", "POST"),
            ("collections/x/points", "DELETE"),
            ("collections/x/points", "PATCH"),
            ("collections/x/points/search", "GET"),
            ("collections/x/points/delete", "PUT"),
            ("collections/x/points/payload", "DELETE"),
            ("collections/x/points/payload", "PATCH"),
            ("collections/x/index", "POST"),
            ("collections/x/index", "DELETE"),
        ],
    )
    def test_any_other_method_is_refused(self, path: str, method: str):
        assert _is_allowed(path, method) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("DELETE", "collections/x/points"),
            ("PATCH", "collections/x/points"),
            ("POST", "collections"),
            ("POST", "collections/x"),
            ("GET", "collections/x/points/search"),
            ("DELETE", "collections/x/index"),
        ],
    )
    async def test_a_refused_method_never_reaches_qdrant(
        self, client: AsyncClient, mock_upstream, method: str, path: str
    ):
        resp = await client.request(method, f"/v1/qdrant/{path}")

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert resp.json()["detail"] == f"Qdrant endpoint not allowed: {method} /{path}"
        assert mock_upstream.requests == []


class TestForwardedQuery:
    """Qdrant gets only the query parameters the proxy knows, and every write waits."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "path", "body", "query", "forwarded"),
        [
            ("PUT", "points", {"points": []}, "wait=false", "wait=true"),
            ("PUT", "points", {"points": []}, "", "wait=true"),
            ("PUT", "points", {"points": []}, "wait=true&ordering=strong&timeout=9", "wait=true"),
            ("POST", "points/delete", {"points": [1]}, "wait=false", "wait=true"),
            ("POST", "points/payload", {"payload": {"a": 1}, "points": [1]}, "", "wait=true"),
            ("PUT", "index", {"field_name": "type", "field_schema": "keyword"}, "", "wait=true"),
            ("POST", "points/search", {"vector": [0.1], "limit": 5}, "timeout=5", "timeout=5"),
            (
                "POST",
                "points/search",
                {"vector": [0.1], "limit": 5},
                "timeout=86400&consistency=all",
                "timeout=30",
            ),
            ("POST", "points/scroll", {"limit": 5}, "timeout=0", ""),
            ("POST", "points/count", {}, "timeout=-1", ""),
            ("POST", "points/count", {}, "timeout=1e9", ""),
            ("PATCH", "", {"on_disk_payload": True}, "timeout=5", "timeout=5"),
            ("DELETE", "", None, "timeout=600", "timeout=30"),
            ("GET", "", None, "anything=1", ""),
        ],
    )
    async def test_only_what_the_proxy_knows_reaches_qdrant(
        self,
        client: AsyncClient,
        mock_upstream,
        method: str,
        path: str,
        body: dict | None,
        query: str,
        forwarded: str,
    ):
        name = _scoped("mine")
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE)
        url = "/v1/qdrant/collections/mine" + (f"/{path}" if path else "")

        resp = await client.request(
            method, f"{url}?{query}" if query else url, json=body if body is not None else None
        )

        assert resp.status_code == status.HTTP_200_OK
        upstream_path = f"/collections/{name}" + (f"/{path}" if path else "")
        [sent] = mock_upstream.requests_to(method, upstream_path)
        assert urlsplit(sent["url"]).query == forwarded

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", ["timeout=1", "timeout=30&wait=true", "wait=false"])
    async def test_a_create_waits_as_long_as_qdrant_does(
        self, client: AsyncClient, mock_upstream, query: str
    ):
        """A create Qdrant stops waiting for may still be applied: the client does not say when."""
        resp = await client.put(f"/v1/qdrant/collections/new?{query}", json=IDE_COLLECTION)

        assert resp.status_code == status.HTTP_200_OK
        [sent] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('new')}")
        assert urlsplit(sent["url"]).query == ""


class TestPayloadUpdates:
    """A payload update names its points and writes a bounded amount."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["POST", "PUT"])
    @pytest.mark.parametrize(
        "body",
        [
            # One small request would write the payload to every point.
            pytest.param({"payload": {"tag": "x"}, "filter": {"must": []}}, id="filter"),
            pytest.param(
                {"payload": {"tag": "x"}, "points": [1], "filter": {"must": []}},
                id="points-and-filter",
            ),
            pytest.param({"payload": {"tag": "x"}}, id="no-points"),
            pytest.param({"payload": "x", "points": [1]}, id="payload-not-an-object"),
            pytest.param({"points": [1]}, id="no-payload"),
            # Qdrant writes the payload wherever in each point a key (a JSON
            # path) leads: a[] is every element of the array a, so one small
            # request could write it thousands of times into one point.
            pytest.param({"payload": {"tag": "x"}, "points": [1], "key": "a[]"}, id="wildcard-key"),
            pytest.param(
                {"payload": {"tag": "x"}, "points": [1], "key": "a[].b[]"}, id="nested-key"
            ),
            pytest.param({"payload": {"tag": "x"}, "points": [1], "key": "meta"}, id="key"),
        ],
    )
    async def test_a_payload_update_names_its_points(
        self, client: AsyncClient, mock_upstream, method: str, body: dict
    ):
        resp = await client.request(method, "/v1/qdrant/collections/mine/points/payload", json=body)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    async def test_a_payload_update_writes_a_bounded_amount(
        self, client: AsyncClient, mock_upstream
    ):
        mock_upstream.add_collection(_scoped("mine"), strict_mode=STRICT_MODE)
        blob = {"blob": "x" * 64 * 1024}

        # 64 KiB to 100 points: 6.4 MiB written by a 65 KiB request.
        refused = await client.post(
            "/v1/qdrant/collections/mine/points/payload",
            json={"payload": blob, "points": list(range(100))},
        )
        within = await client.post(
            "/v1/qdrant/collections/mine/points/payload",
            json={"payload": blob, "points": list(range(10))},
        )

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert "at most 4 MiB" in refused.json()["detail"]
        assert within.status_code == status.HTTP_200_OK
        [sent] = mock_upstream.requests_to("POST", f"/collections/{_scoped('mine')}/points/payload")
        assert json.loads(sent["data"]) == {"payload": blob, "points": list(range(10))}

    @pytest.mark.asyncio
    async def test_only_the_fields_of_an_update_by_id_are_forwarded(
        self, client: AsyncClient, mock_upstream
    ):
        mock_upstream.add_collection(_scoped("mine"), strict_mode=STRICT_MODE)
        body = {"payload": {"a": 1}, "points": [1, 2], "key": None, "shard_key": "s", "x": 1}

        resp = await client.put("/v1/qdrant/collections/mine/points/payload", json=body)

        assert resp.status_code == status.HTTP_200_OK
        [sent] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('mine')}/points/payload")
        assert json.loads(sent["data"]) == {"payload": {"a": 1}, "points": [1, 2]}

    @pytest.mark.asyncio
    async def test_a_key_is_refused_however_little_the_request_writes(
        self, client: AsyncClient, mock_upstream
    ):
        """The bound counts the payload once a point; a wildcard key writes it once an element."""
        mock_upstream.add_collection(_scoped("mine"), strict_mode=STRICT_MODE)
        # One point holds an array of 40,000 empty objects: about 120 KB to upsert.
        point = {"id": 1, "vector": [0.015625] * 1024, "payload": {"a": [{}] * 40_000}}
        upsert = await client.put("/v1/qdrant/collections/mine/points", json={"points": [point]})
        assert upsert.status_code == status.HTTP_200_OK

        # 2 KiB a point by the bound; in Qdrant, 2 KiB into each of the 40,000.
        update = {"payload": {"x": "y" * 2048}, "points": [1], "key": "a[]"}
        resp = await client.post("/v1/qdrant/collections/mine/points/payload", json=update)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert "key" in resp.json()["detail"]
        assert (
            mock_upstream.requests_to("POST", f"/collections/{_scoped('mine')}/points/payload")
            == []
        )


class TestPayloadIndexes:
    """A collection's payload indexes are few, of bounded types, and kept on disk."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("schema", "forwarded"),
        [
            pytest.param("keyword", {"type": "keyword", "on_disk": True}, id="keyword"),
            pytest.param(
                {"type": "keyword", "is_tenant": True, "on_disk": False},
                {"type": "keyword", "is_tenant": True, "on_disk": True},
                id="keyword-params",
            ),
            pytest.param(
                {"type": "integer", "lookup": True, "range": False},
                {"type": "integer", "lookup": True, "range": False, "on_disk": True},
                id="integer-params",
            ),
            # Qdrant reads memory over on_disk: "pinned" keeps the index in RAM.
            pytest.param(
                {"type": "keyword", "on_disk": True, "memory": "pinned"},
                {"type": "keyword", "on_disk": True},
                id="keyword-in-memory",
            ),
            pytest.param("bool", "bool", id="bool"),
            pytest.param({"type": "bool", "memory": "cold"}, {"type": "bool"}, id="bool-placed"),
            # One entry per element of an array, a prefix index, and options
            # the proxy does not know are dropped; the rest of each type's kept.
            pytest.param(
                {
                    "type": "keyword",
                    "is_tenant": True,
                    "enable_hnsw": False,
                    "prefix": True,
                    "nested": "offers",
                    "something_new": {"size": 10**9},
                },
                {"type": "keyword", "is_tenant": True, "enable_hnsw": False, "on_disk": True},
                id="keyword-unknown-options",
            ),
            pytest.param(
                {"type": "integer", "is_principal": True, "nested": "offers", "prefix": True},
                {"type": "integer", "is_principal": True, "on_disk": True},
                id="integer-unknown-options",
            ),
            pytest.param(
                {"type": "float", "is_principal": True, "is_tenant": True, "lookup": True},
                {"type": "float", "is_principal": True, "on_disk": True},
                id="float-options-of-other-types",
            ),
            pytest.param(
                {"type": "uuid", "is_tenant": True, "nested": "ids"},
                {"type": "uuid", "is_tenant": True, "on_disk": True},
                id="uuid-unknown-options",
            ),
            pytest.param(
                {"type": "bool", "on_disk": True, "enable_hnsw": False, "nested": "flags"},
                {"type": "bool", "on_disk": True, "enable_hnsw": False},
                id="bool-unknown-options",
            ),
        ],
    )
    async def test_an_index_is_kept_on_disk(
        self, client: AsyncClient, mock_upstream, schema, forwarded
    ):
        mock_upstream.add_collection(_scoped("mine"), strict_mode=STRICT_MODE)

        resp = await client.put(
            "/v1/qdrant/collections/mine/index", json={"field_name": "f", "field_schema": schema}
        )

        assert resp.status_code == status.HTTP_200_OK
        [sent] = mock_upstream.requests_to("PUT", f"/collections/{_scoped('mine')}/index")
        assert json.loads(sent["data"]) == {"field_name": "f", "field_schema": forwarded}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({"field_name": "code", "field_schema": "text"}, id="text"),
            pytest.param(
                {"field_name": "code", "field_schema": {"type": "text", "tokenizer": "word"}},
                id="text-params",
            ),
            pytest.param({"field_name": "where", "field_schema": "geo"}, id="geo"),
            pytest.param({"field_name": "f", "field_schema": ["keyword"]}, id="list"),
            pytest.param(
                {"field_name": "f", "field_schema": {"type": ["keyword"]}}, id="list-type"
            ),
            pytest.param({"field_name": "f", "field_schema": None}, id="no-schema"),
            pytest.param({"field_schema": "keyword"}, id="no-field"),
            pytest.param({"field_name": "", "field_schema": "keyword"}, id="empty-field"),
        ],
    )
    async def test_any_other_index_is_refused(self, client: AsyncClient, mock_upstream, body: dict):
        resp = await client.put("/v1/qdrant/collections/mine/index", json=body)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    async def test_a_collection_has_a_bounded_number_of_indexes(
        self, client: AsyncClient, mock_upstream
    ):
        limit = qdrant_proxy.MAX_PAYLOAD_INDEXES
        indexed = {f"f{i}": {"data_type": "keyword"} for i in range(limit)}
        mock_upstream.add_collection(
            _scoped("mine"), strict_mode=STRICT_MODE, payload_schema=indexed
        )

        refused = await client.put(
            "/v1/qdrant/collections/mine/index",
            json={"field_name": "one-more", "field_schema": "keyword"},
        )
        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert f"at most {limit} payload indexes" in refused.json()["detail"]
        assert mock_upstream.requests_to("PUT", f"/collections/{_scoped('mine')}/index") == []

        # A field indexed already is Qdrant's to answer.
        again = await client.put(
            "/v1/qdrant/collections/mine/index",
            json={"field_name": "f3", "field_schema": "keyword"},
        )
        assert again.status_code == status.HTTP_200_OK
        assert qdrant_proxy._account_locks == {}


class TestFieldNames:
    """A payload index's field is taken only in the form Qdrant reports it.

    Qdrant reads a field name as a JSON path, so several spellings name one
    index, and reports the index, in ``payload_schema``, under one of them --
    as the stand-in does (``qdrant_field``). The proxy counts, reads back and
    drops an index by the name it was sent, so it takes a name only when it is
    the one Qdrant reports: two names it takes are then two indexes. It drops
    an index with a request that names the field in its URL, so the name is
    also short enough for Qdrant to read that URL.
    """

    @staticmethod
    async def _index(client: AsyncClient, field: str):
        return await client.put(
            "/v1/qdrant/collections/mine/index",
            json={"field_name": field, "field_schema": "keyword"},
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "field",
        [
            pytest.param("type", id="key"),
            pytest.param("pathSegments.0", id="nested-key"),
            pytest.param("a-b_c.D9", id="every-kind-of-key"),
            pytest.param("tags[]", id="every-element"),
            pytest.param("tags[0]", id="one-element"),
            pytest.param("rows[10][]", id="nested-arrays"),
            pytest.param("a[2].b[].c", id="path"),
            pytest.param("x" * qdrant_proxy.MAX_FIELD_NAME_LENGTH, id="longest"),
        ],
    )
    async def test_a_field_in_the_form_qdrant_reports_is_forwarded_as_sent(
        self, client: AsyncClient, mock_upstream, field: str
    ):
        name = _scoped("mine")
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE)

        resp = await self._index(client, field)

        assert resp.status_code == status.HTTP_200_OK
        [sent] = mock_upstream.requests_to("PUT", f"/collections/{name}/index")
        assert json.loads(sent["data"])["field_name"] == field
        # Qdrant reports the index under the very name the proxy compares.
        assert set(mock_upstream.collections[name]["payload_schema"]) == {field}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("spelling", "field"),
        [
            pytest.param('"x"', "x", id="quoted-key"),
            pytest.param('"pathSegments".0', "pathSegments.0", id="quoted-first-key"),
            pytest.param('a."b"', "a.b", id="quoted-inner-key"),
            pytest.param("a[01]", "a[1]", id="leading-zero"),
            pytest.param("a[00]", "a[0]", id="zeros"),
            pytest.param("rows[1][007]", "rows[1][7]", id="nested-leading-zeros"),
        ],
    )
    async def test_of_the_spellings_of_one_index_only_its_name_is_taken(
        self, client: AsyncClient, mock_upstream, spelling: str, field: str
    ):
        # Qdrant reads both as one index, which it reports as *field*.
        assert qdrant_field(spelling) == qdrant_field(field) == field
        name = _scoped("mine")
        mock_upstream.add_collection(name, strict_mode=STRICT_MODE)

        refused = await self._index(client, spelling)
        taken = await self._index(client, field)

        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert "only as Qdrant reports it" in refused.json()["detail"]
        assert taken.status_code == status.HTTP_200_OK
        [sent] = mock_upstream.requests_to("PUT", f"/collections/{name}/index")
        assert json.loads(sent["data"])["field_name"] == field
        assert set(mock_upstream.collections[name]["payload_schema"]) == {field}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "field",
        [
            # Qdrant reports these as sent, but the proxy takes no quoted key,
            # and no key past ASCII, whose quoting it would have to know.
            pytest.param('"a b"', id="key-that-needs-quotes"),
            pytest.param("clé", id="non-ascii-key"),
            # Qdrant cannot read these as a path.
            pytest.param("a b", id="space"),
            pytest.param(".a", id="leading-dot"),
            pytest.param("a.", id="trailing-dot"),
            pytest.param("a..b", id="empty-key"),
            pytest.param("[0]", id="no-key"),
            pytest.param("a[-1]", id="negative-index"),
            pytest.param("a[1", id="open-bracket"),
            pytest.param("a/b", id="slash"),
            pytest.param("a\nb", id="newline"),
            pytest.param("a\n", id="trailing-newline"),
            # Longer than a drop's URL should carry.
            pytest.param("x" * (qdrant_proxy.MAX_FIELD_NAME_LENGTH + 1), id="too-long"),
        ],
    )
    async def test_a_field_in_any_other_form_is_refused(
        self, client: AsyncClient, mock_upstream, field: str
    ):
        mock_upstream.add_collection(_scoped("mine"), strict_mode=STRICT_MODE)

        resp = await self._index(client, field)

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert "only as Qdrant reports it" in resp.json()["detail"]
        assert mock_upstream.requests == []

    @pytest.mark.asyncio
    async def test_over_the_wire_a_field_too_long_to_drop_is_refused(
        self, client: AsyncClient, over_tcp: FakeQdrant
    ):
        """While Qdrant is slow, fields too long for a drop's URL could not be dropped again.

        The stand-in's HTTP server (aiohttp) reads a request line of at most
        8190 bytes. Qdrant's limit is larger, but there is one; a body, which
        names the field of a create, may be far longer.
        """
        limit = qdrant_proxy.MAX_PAYLOAD_INDEXES
        name = _scoped("mine")
        indexed = {f"f{i}": {"data_type": "keyword"} for i in range(limit - 1)}
        over_tcp.add_collection(name, strict_mode=STRICT_MODE, payload_schema=indexed)
        over_tcp.index_status = over_tcp.delete_status = 500

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            async with over_tcp.busy():
                responses = [await self._index(client, char * 9000) for char in "xyz"]
            await over_tcp.settled()

        assert [resp.status_code for resp in responses] == [status.HTTP_403_FORBIDDEN] * 3
        assert (
            f"at most {qdrant_proxy.MAX_FIELD_NAME_LENGTH} characters"
            in (responses[0].json()["detail"])
        )
        assert over_tcp.requests == []
        assert set(over_tcp.collections[name]["payload_schema"]) == set(indexed)
        mock_logger.error.assert_not_called()


def _index_outcomes(mock_logger) -> list[str]:
    """What the proxy logged it did with each index create Qdrant did not confirm."""
    return [
        call.kwargs["extra"]["outcome"]
        for call in mock_logger.info.call_args_list
        if call.args[0] == "qdrant_proxy unconfirmed_index"
    ]


class TestUnconfirmedIndexes:
    """An index create Qdrant answered with an error, or not in time, may have made it all the same.

    A distributed Qdrant creates a payload index through consensus, as it
    creates a collection, and may apply one whose commit it stopped waiting
    for. After any answer but a refusal (4xx) to a create for a field with no
    index, the proxy reads the collection's indexes back: an index past the
    collection's share is dropped again, as is one not there yet, and Qdrant
    applies the drop after the create.
    """

    @pytest.fixture(autouse=True)
    def _mine(self, mock_upstream):
        """The caller's collection, one payload index short of its share."""
        indexed = {
            f"f{i}": {"data_type": "keyword"} for i in range(qdrant_proxy.MAX_PAYLOAD_INDEXES - 1)
        }
        mock_upstream.add_collection(
            _scoped("mine"), strict_mode=STRICT_MODE, payload_schema=indexed
        )

    @pytest.fixture(params=["server-error", "no-answer"])
    def unconfirmed(self, request, monkeypatch, mock_upstream) -> _Unconfirmed:
        """Qdrant indexes the field but answers its create with a 500, or too late."""
        if request.param == "server-error":
            mock_upstream.index_status = 500
            return _Unconfirmed(500, "consensus operation commit failed")
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_TIMEOUT_S", 0.05)
        mock_upstream.index_answer_delay = 5
        return _Unconfirmed(502, "Qdrant backend unavailable")

    @staticmethod
    async def _index(client: AsyncClient, field: str):
        return await client.put(
            "/v1/qdrant/collections/mine/index",
            json={"field_name": field, "field_schema": "keyword"},
        )

    @staticmethod
    def _indexed(mock_upstream) -> set[str]:
        return set(mock_upstream.collections[_scoped("mine")]["payload_schema"])

    @staticmethod
    def _another_process_indexes(mock_upstream) -> None:
        """Another gateway process indexes a field of the collection as Qdrant applies a create."""

        def index(collection: str) -> None:
            schema = mock_upstream.collections[collection]["payload_schema"]
            schema["theirs"] = {"data_type": "keyword"}

        mock_upstream.while_indexing = index

    @pytest.mark.asyncio
    async def test_an_index_made_within_the_share_is_checked_and_kept(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        name = _scoped("mine")

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await self._index(client, "path")

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        # Read back, as after a 200.
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PUT", f"/collections/{name}/index"),
            ("GET", f"/collections/{name}"),
        ]
        assert "path" in self._indexed(mock_upstream)
        assert _index_outcomes(mock_logger) == ["kept"]

    @pytest.mark.asyncio
    async def test_an_index_made_past_the_share_is_dropped_again(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        self._another_process_indexes(mock_upstream)

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await self._index(client, "path")
        await mock_upstream.settled()

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert mock_upstream.requests_to("DELETE", f"/collections/{_scoped('mine')}/index/path")
        assert "path" not in self._indexed(mock_upstream)
        assert "theirs" in self._indexed(mock_upstream)
        assert len(self._indexed(mock_upstream)) == qdrant_proxy.MAX_PAYLOAD_INDEXES
        warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert "qdrant_proxy payload_index_over_limit" in warnings
        assert _index_outcomes(mock_logger) == ["dropped: past the limit"]

    @pytest.mark.asyncio
    async def test_an_index_that_cannot_be_read_back_is_dropped_again(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        answer = mock_upstream.request
        name = _scoped("mine")

        async def unreadable(method, url, **kwargs):
            asked = mock_upstream.requests_to("PUT", f"/collections/{name}/index")
            if method == "GET" and asked:
                raise aiohttp.ClientConnectionError("down")
            return await answer(method, url, **kwargs)

        monkeypatch.setattr(mock_upstream, "request", unreadable)

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await self._index(client, "path")
        await mock_upstream.settled()

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert "path" not in self._indexed(mock_upstream)
        assert _index_outcomes(mock_logger) == ["dropped: cannot be read"]

    @pytest.mark.asyncio
    async def test_an_index_not_there_is_dropped_all_the_same(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        """Qdrant may still be applying the create: it applies the drop after it."""
        mock_upstream.applies_indexes = False
        name = _scoped("mine")

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await self._index(client, "path")

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PUT", f"/collections/{name}/index"),
            ("GET", f"/collections/{name}"),
            ("DELETE", f"/collections/{name}/index/path"),
        ]
        assert _index_outcomes(mock_logger) == ["dropped: not there yet"]
        assert _removals(mock_logger, _DROP_LINES) == []

    @pytest.mark.asyncio
    async def test_indexes_qdrant_applies_after_the_check_are_dropped_too(
        self, client: AsyncClient, mock_upstream, monkeypatch, unconfirmed: _Unconfirmed
    ):
        """Qdrant is slow: the account's index creates are applied only after the proxy looked.

        Each create is counted while none of the others is there, so each is
        let through at the collection's last free place. Each is dropped all
        the same, and Qdrant applies each drop after its create, even one the
        proxy stopped waiting for: the collection ends where it started.
        """
        monkeypatch.setattr(qdrant_proxy, "_UPSTREAM_TIMEOUT_S", 0.05)
        fields = [f"late-{i}" for i in range(3)]
        before = self._indexed(mock_upstream)

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            async with mock_upstream.busy():
                responses = [await self._index(client, field) for field in fields]
                assert self._indexed(mock_upstream) == before
        await mock_upstream.settled()

        assert [r.status_code for r in responses] == [unconfirmed.status] * len(fields)
        assert self._indexed(mock_upstream) == before
        for field in fields:
            path = f"/collections/{_scoped('mine')}/index/{field}"
            assert len(mock_upstream.requests_to("DELETE", path)) == 1
        assert _index_outcomes(mock_logger) == ["dropped: not there yet"] * len(fields)
        # Each drop went unanswered in time and was applied after: logged as one
        # Qdrant may still apply, not as one that failed.
        assert _removals(mock_logger, _DROP_LINES) == [
            ("warning", "qdrant_proxy unconfirmed_index_drop")
        ] * len(fields)

    @pytest.mark.asyncio
    async def test_an_index_the_collection_has_is_left_alone(
        self, client: AsyncClient, mock_upstream, unconfirmed: _Unconfirmed
    ):
        """An error does not say that the index there is a new one: it is the collection's."""
        name = _scoped("mine")

        resp = await self._index(client, "f3")

        assert resp.status_code == unconfirmed.status
        assert unconfirmed.says in resp.text
        assert "f3" in self._indexed(mock_upstream)
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PUT", f"/collections/{name}/index"),
        ]

    @pytest.mark.asyncio
    async def test_an_index_made_past_the_share_after_a_200_is_dropped_and_refused(
        self, client: AsyncClient, mock_upstream
    ):
        """A create racing in another gateway process takes the collection's last place first."""
        self._another_process_indexes(mock_upstream)
        name = _scoped("mine")

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await self._index(client, "path")

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        limit = qdrant_proxy.MAX_PAYLOAD_INDEXES
        assert f"at most {limit} payload indexes" in resp.json()["detail"]
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PUT", f"/collections/{name}/index"),
            ("GET", f"/collections/{name}"),
            ("DELETE", f"/collections/{name}/index/path"),
        ]
        assert "path" not in self._indexed(mock_upstream)
        assert len(self._indexed(mock_upstream)) == limit
        warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert "qdrant_proxy payload_index_over_limit" in warnings
        assert qdrant_proxy._account_locks == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "logged", "stays"),
        [
            pytest.param(
                500, [("warning", "qdrant_proxy unconfirmed_index_drop")], False, id="server-error"
            ),
            pytest.param(
                403, [("error", "qdrant_proxy payload_index_not_removed")], True, id="refused"
            ),
        ],
    )
    async def test_a_drop_is_logged_by_what_qdrant_answered(
        self,
        client: AsyncClient,
        mock_upstream,
        answer: int,
        logged: list[tuple[str, str]],
        stays: bool,
    ):
        self._another_process_indexes(mock_upstream)
        mock_upstream.delete_status = answer

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await self._index(client, "path")
        await mock_upstream.settled()

        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert _removals(mock_logger, _DROP_LINES) == logged
        assert ("path" in self._indexed(mock_upstream)) is stays

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("collection", "refused"),
        [
            pytest.param("gone", status.HTTP_404_NOT_FOUND, id="no-collection"),
            pytest.param("mine", status.HTTP_403_FORBIDDEN, id="forbidden"),
        ],
    )
    async def test_an_index_create_qdrant_refused_is_answered_as_it_is(
        self, client: AsyncClient, mock_upstream, collection: str, refused: int
    ):
        """A 4xx means nothing was made: Qdrant's answer, and no request of the proxy's own."""
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        if refused == status.HTTP_403_FORBIDDEN:
            mock_upstream.index_status = refused
        name = _scoped(collection)

        resp = await client.put(
            f"/v1/qdrant/collections/{collection}/index",
            json={"field_name": "path", "field_schema": "keyword"},
        )
        await mock_upstream.settled()

        assert resp.status_code == refused
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}"),
            ("PUT", f"/collections/{name}/index"),
        ]
        assert "path" not in self._indexed(mock_upstream)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("why", ["no-connection", "no-connection-in-time"])
    async def test_an_index_create_qdrant_never_got_is_not_checked(
        self, client: AsyncClient, mock_upstream, monkeypatch, why: str
    ):
        """An index create never sent made nothing: no read, no drop, nothing to remember."""
        name = _scoped("mine")
        answer = mock_upstream.request

        async def unsent(method, url, **kwargs):
            if method == "PUT":
                raise _never_sent(why)
            return await answer(method, url, **kwargs)

        monkeypatch.setattr(mock_upstream, "request", unsent)

        with patch("serving.servers.routers.qdrant_proxy.logger") as mock_logger:
            resp = await self._index(client, "path")

        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert [(r["method"], r["path"]) for r in mock_upstream.requests] == [
            ("GET", f"/collections/{name}")
        ]
        assert _index_outcomes(mock_logger) == []
        assert _removals(mock_logger, _DROP_LINES) == []
        assert qdrant_proxy._unconfirmed_removals == {}

    @pytest.mark.asyncio
    async def test_an_index_create_cut_short_is_not_kept(self, mock_upstream):
        """Qdrant has indexed the field, but its answer comes after the request's deadline."""
        base_url = "http://qdrant:6333"
        name = _scoped("mine")
        index = {"field_name": "path", "field_schema": {"type": "keyword", "on_disk": True}}

        async def send():
            await mock_upstream.request(
                "PUT", f"{base_url}/collections/{name}/index", data=json.dumps(index).encode()
            )
            await asyncio.Event().wait()

        with anyio.move_on_after(0.1) as deadline:
            await qdrant_proxy._create_payload_index(
                mock_upstream, base_url, {}, name, "path", TEST_USER_ID, "request-1", send
            )

        assert deadline.cancelled_caught
        assert mock_upstream.requests_to("DELETE", f"/collections/{name}/index/path")
        assert "path" not in self._indexed(mock_upstream)
        assert qdrant_proxy._account_locks == {}


class TestIdeIndexer:
    """Roo Code and Kilo Code index, search and clear a workspace as before."""

    @pytest.mark.asyncio
    async def test_a_workspace_is_indexed_searched_and_removed(
        self, client: AsyncClient, mock_upstream
    ):
        workspace = "ws-5f0c6a1e9b2d4c37"
        name = _scoped(workspace)
        url = f"/v1/qdrant/collections/{workspace}"

        mock_upstream.set_response(200, b'{"title":"qdrant - vector search engine"}')
        assert (await client.get("/v1/qdrant/")).status_code == 200
        mock_upstream.set_response(404, b'{"status":{"error":"Not found"}}')
        assert (await client.get(url)).status_code == 404

        mock_upstream.set_response(200, b'{"result":{"operation_id":1,"status":"completed"}}')
        assert (await client.put(url, json=IDE_COLLECTION)).status_code == 200
        for field in ["type", *(f"pathSegments.{i}" for i in range(5))]:
            index = {"field_name": field, "field_schema": "keyword"}
            assert (await client.put(f"{url}/index?wait=true", json=index)).status_code == 200
        assert set(mock_upstream.collections[name]["payload_schema"]) == {
            "type",
            *(f"pathSegments.{i}" for i in range(5)),
        }

        # A batch of 60 chunks, each a bge-m3 vector and its code: forwarded as
        # sent, without a check first, as the proxy created the collection.
        points = {
            "points": [
                {
                    "id": f"00000000-0000-0000-0000-{i:012d}",
                    "vector": [0.015625] * 1024,
                    "payload": {
                        "filePath": f"src/file{i}.ts",
                        "codeChunk": "x" * 1000,
                        "startLine": 1,
                        "endLine": 40,
                        "pathSegments": {"0": "src", "1": f"file{i}.ts"},
                    },
                }
                for i in range(60)
            ]
        }
        mock_upstream.requests.clear()
        upsert = await client.put(f"{url}/points?wait=true", json=points)
        assert upsert.status_code == 200
        assert [r["method"] for r in mock_upstream.requests] == ["PUT"]
        assert json.loads(mock_upstream.last_request["data"]) == points

        search = {
            "vector": [0.015625] * 1024,
            "filter": {"must": [{"key": "pathSegments.0", "match": {"value": "src"}}]},
            "score_threshold": 0.4,
            "limit": 50,
            "params": {"hnsw_ef": 128, "exact": False},
            "with_payload": {"include": ["filePath", "codeChunk", "startLine", "endLine"]},
        }
        assert (await client.post(f"{url}/points/search", json=search)).status_code == 200
        stale = {"filter": {"should": [{"key": "filePath", "match": {"value": "src/file1.ts"}}]}}
        assert (await client.post(f"{url}/points/delete?wait=true", json=stale)).status_code == 200
        assert (await client.post(f"{url}/points", json={"ids": [1]})).status_code == 200

        assert (await client.delete(url)).status_code == 200
        assert name not in mock_upstream.collections
