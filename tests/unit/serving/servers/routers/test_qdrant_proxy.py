"""Unit tests for the Qdrant reverse proxy router.

Covers pure helper functions (allowlist, namespace scoping, response filtering),
auth gating, endpoint allowlist enforcement, upstream proxy forwarding, response
de-scoping, and structured logging.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from fastapi import FastAPI, status
from httpx import ASGITransport, AsyncClient

from serving.servers.deps import AppServices
from serving.servers.routers.qdrant_proxy import (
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

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TEST_USER_ID = "user-abc-123"
OTHER_USER_ID = "user-xyz-999"


def _scoped(name: str, uid: str = TEST_USER_ID) -> str:
    """Shortcut for expected scoped name."""
    return _scope_collection(name, uid)


# ---------------------------------------------------------------------------
# Mock upstream that implements AsyncHTTPClient.request()
# ---------------------------------------------------------------------------


class _MockQdrantUpstream:
    """Controllable stand-in for ``AsyncHTTPClient.shared()``."""

    def __init__(self) -> None:
        self.last_request: dict[str, Any] | None = None
        self.requests: list[dict[str, Any]] = []
        self._status = 200
        self._body = b"{}"
        self._content_type = "application/json"
        #: What ``GET /collections`` answers: the instance's collections, which
        #: the proxy also reads before it creates one.
        self.listing = b'{"result":{"collections":[]}}'

    def set_response(
        self, status: int = 200, body: bytes = b"{}", content_type: str = "application/json"
    ) -> None:
        self._status = status
        self._body = body
        self._content_type = content_type

    async def request(
        self,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: Any = None,
        max_body_bytes: int | None = None,
    ) -> tuple[int, bytes, str]:
        self.last_request = {
            "method": method,
            "url": url,
            "data": data,
            "headers": headers,
            "max_body_bytes": max_body_bytes,
        }
        self.requests.append(self.last_request)
        if method == "GET" and url.endswith("/collections"):
            return 200, self.listing, "application/json"
        return self._status, self._body, self._content_type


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


@pytest.fixture
def mock_upstream(monkeypatch) -> _MockQdrantUpstream:
    """Replace AsyncHTTPClient.shared() with a controllable mock."""
    from serving.http import AsyncHTTPClient

    mock = _MockQdrantUpstream()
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
    async def test_preserves_query_params(self, client: AsyncClient, mock_upstream):
        mock_upstream.set_response(200, b'{"result":{}}')
        await client.put("/v1/qdrant/collections/my_col/points?wait=true", content=b'{"points":[]}')
        assert mock_upstream.last_request is not None
        assert "wait=true" in mock_upstream.last_request["url"]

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
    async def test_create_from_another_collection_copies_only_the_callers_own(
        self, client: AsyncClient, mock_upstream
    ):
        mock_upstream.set_response(200, b'{"result":true}')
        victim = _scope_collection("secret", OTHER_USER_ID)
        body = {"vectors": {"size": 4, "distance": "Cosine"}, "init_from": {"collection": victim}}

        resp = await client.put("/v1/qdrant/collections/copy", json=body)

        assert resp.status_code == status.HTTP_200_OK
        assert mock_upstream.last_request["url"] == (
            f"http://qdrant:6333/collections/{_scoped('copy')}"
        )
        assert self._forwarded(mock_upstream)["init_from"] == {"collection": _scoped(victim)}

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

        async def stalled(method, url, **kwargs):
            nonlocal entered
            entered += 1
            await release.wait()
            return 200, b'{"result":{}}', "application/json"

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
        sent = json.loads(mock_upstream.last_request["data"])
        assert sent == {
            "vectors": {
                "size": 1024,
                "distance": "Cosine",
                "on_disk": True,
                "hnsw_config": {"m": 64},
            },
            "hnsw_config": {"m": 64, "ef_construct": 512, "payload_m": 64, "on_disk": True},
            "on_disk_payload": True,
        }

    @pytest.mark.asyncio
    async def test_an_ide_indexers_collection_passes_as_sent(
        self, client: AsyncClient, mock_upstream
    ):
        body = {
            "vectors": {"size": 1536, "distance": "Cosine", "on_disk": True},
            "hnsw_config": {"m": 64, "ef_construct": 512, "on_disk": True},
        }
        resp = await client.put("/v1/qdrant/collections/ws-abc123", json=body)
        assert resp.status_code == status.HTTP_200_OK
        assert json.loads(mock_upstream.last_request["data"]) == body

    @pytest.mark.asyncio
    async def test_an_update_cannot_change_them_either(self, client: AsyncClient, mock_upstream):
        body = {
            "params": {"replication_factor": 5},
            "optimizers_config": {"indexing_threshold": 0},
            "vectors": {"": {"on_disk": True, "hnsw_config": {"ef_construct": 9000}}},
        }
        resp = await client.patch("/v1/qdrant/collections/mine", json=body)
        assert resp.status_code == status.HTTP_200_OK
        sent = json.loads(mock_upstream.last_request["data"])
        assert sent == {"vectors": {"": {"on_disk": True, "hnsw_config": {"ef_construct": 512}}}}

    @pytest.mark.asyncio
    async def test_points_are_forwarded_unchanged(self, client: AsyncClient, mock_upstream):
        raw = b'{"points":[{"id":1,"vector":[0.1],"payload":{"shard_number":3}}]}'
        await client.put("/v1/qdrant/collections/mine/points", content=raw)
        assert mock_upstream.last_request["data"] == raw

    def _listing(self, own: int, others: int = 5) -> bytes:
        names = [_scoped(f"ws-{i}") for i in range(own)]
        names += [_scoped(f"ws-{i}", OTHER_USER_ID) for i in range(others)]
        return json.dumps({"result": {"collections": [{"name": n} for n in names]}}).encode()

    @pytest.mark.asyncio
    async def test_an_account_keeps_a_bounded_number_of_collections(
        self, client: AsyncClient, mock_upstream
    ):
        from serving.servers.routers import qdrant_proxy

        limit = qdrant_proxy.MAX_COLLECTIONS_PER_USER
        mock_upstream.listing = self._listing(limit - 1, others=500)
        body = {"vectors": {"size": 4, "distance": "Dot"}}

        created = await client.put("/v1/qdrant/collections/new-one", json=body)
        assert created.status_code == status.HTTP_200_OK

        mock_upstream.listing = self._listing(limit)
        mock_upstream.requests.clear()
        refused = await client.put("/v1/qdrant/collections/one-more", json=body)
        assert refused.status_code == status.HTTP_403_FORBIDDEN
        assert "at most" in refused.json()["detail"]
        # Only the listing was read: nothing was created.
        assert [r["method"] for r in mock_upstream.requests] == ["GET"]

        # An existing collection is Qdrant's to answer.
        existing = await client.put("/v1/qdrant/collections/ws-3", json=body)
        assert existing.status_code == status.HTTP_200_OK

    @pytest.mark.asyncio
    async def test_a_collection_is_not_created_when_the_count_cannot_be_read(
        self, client: AsyncClient, mock_upstream
    ):
        mock_upstream.listing = b"not json"
        mock_upstream.requests.clear()
        resp = await client.put("/v1/qdrant/collections/x", json={"vectors": {"size": 4}})
        assert resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert [r["method"] for r in mock_upstream.requests] == ["GET"]
