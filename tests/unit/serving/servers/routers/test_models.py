from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, status
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.servers import registry
from serving.servers.auth import optional_verify_api_key
from serving.servers.deps import AppServices, get_current_user
from serving.servers.routers import models, user_routes
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


class _Adapter(BaseAdapter):
    def __init__(self, cfg: ModelConfig, content: str = "ok"):
        super().__init__(cfg)
        self._content = content

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        return self.format_response(content=self._content, model=self.config.id)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ):  # pragma: no cover
        yield self.format_stream_chunk(model=self.config.id, content=self._content)


class _VisibilityResolver:
    def __init__(self, overrides: dict[str, str]):
        self._overrides = overrides

    async def get_effective_required_role(self, model_id: str, default_role: str) -> str:
        return self._overrides.get(model_id, default_role)


def _cfg(
    *,
    id: str,
    provider: str = "prov",
    context: int = 8192,
    max_out: int = 4096,
    supported: list[str] | None = None,
    tools: bool = False,
    structured: bool = False,
) -> ModelConfig:
    return ModelConfig(
        id=id,
        name=id,
        provider=provider,
        base_url="http://test",
        context_length=context,
        max_output_length=max_out,
        supported_params=supported or ["temperature", "top_p", "max_tokens"],
        supports_tools=tools,
        supports_structured_output=structured,
        input_modalities=["text"],
        output_modalities=["text"],
        quantization="bf16",
    )


@pytest.fixture
async def models_app() -> FastAPI:
    router = FixedRouter()
    # Two adapters to exercise aggregation
    a1 = _Adapter(
        _cfg(
            id="canonical-model",
            provider="provA",
            context=8192,
            max_out=4096,
            supported=["temperature", "top_p", "max_tokens", "seed"],
            tools=True,
            structured=False,
        )
    )
    a2 = _Adapter(
        _cfg(
            id="canonical-model",
            provider="provB",
            context=4096,
            max_out=2048,
            supported=["temperature", "max_tokens"],
            tools=False,
            structured=True,
        )
    )
    router.register_route("alias-model", [(a1, 0.5), (a2, 0.5)])
    router.register_route("canonical-model", [(a1, 1.0)])

    app = FastAPI(title="Models App")
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)
    return app


@pytest.fixture
async def models_client(models_app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    transport = ASGITransport(app=models_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
async def test_unavailable_official_quote_does_not_remove_models_or_report_zero(
    models_client, models_app
):
    config = models_app.state.services.router.routes["canonical-model"].adapters[0][0].config
    config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    with req_ctx.push(pricing_snapshot=None):
        response = await models_client.get("/v1/models")
    assert response.status_code == 200
    entry = next(item for item in response.json()["data"] if item["id"] == "canonical-model")
    assert entry["pricing"] == {}


@pytest.mark.asyncio
async def test_models_aggregation_and_slug(models_client: AsyncClient):
    resp = await models_client.get("/v1/models")
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()["data"]
    items = [m for m in data if m["id"] == "canonical-model"]
    assert len(items) == 1
    item = items[0]
    assert item["context_length"] == 4096
    assert item["max_output_length"] == 2048
    assert item["supported_sampling_parameters"] == ["max_tokens", "temperature"]
    assert "tools" in item["supported_features"]
    assert "json_mode" in item["supported_features"]
    assert "structured_outputs" in item["supported_features"]
    assert item.get("openrouter", {}).get("slug") in {"alias-model", None}


@pytest.mark.asyncio
async def test_models_omit_unpublished_routes():
    router = FixedRouter()
    router.register_route("visible-model", [(_Adapter(_cfg(id="visible-model")), 1.0)])
    router.register_route(
        "staged-model",
        [(_Adapter(_cfg(id="staged-model")), 1.0)],
        published=False,
    )
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")

    assert resp.status_code == status.HTTP_200_OK
    model_ids = {model["id"] for model in resp.json()["data"]}
    assert "visible-model" in model_ids
    assert "staged-model" not in model_ids


@pytest.mark.asyncio
async def test_models_empty_routes_returns_empty_list():
    router = FixedRouter()
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.json()["data"] == []


@pytest.mark.asyncio
async def test_models_single_adapter_no_aggregation():
    router = FixedRouter()
    a = _Adapter(_cfg(id="solo", context=1234, max_out=321, supported=["temperature"], tools=True))
    router.register_route("solo", [(a, 1.0)])
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")
        data = resp.json()["data"]
        item = next(m for m in data if m["id"] == "solo")
        assert item["context_length"] == 1234
        assert item["max_output_length"] == 321
        assert item["supported_sampling_parameters"] == ["temperature"]
        assert "tools" in item["supported_features"]


@pytest.mark.asyncio
async def test_models_openai_provider_is_preserved_for_gpt_style_entry(tmp_path, monkeypatch):
    from serving.servers.auth import optional_verify_api_key

    yaml_text = (
        "models:\n"
        "  - id: gpt-5.5\n"
        "    name: GPT-5.5\n"
        "    provider: openai\n"
        "    required_role: internal\n"
        "    provider_model_id: gpt-5.5\n"
        "    quantization: none\n"
        "    context_length: 1050000\n"
        "    max_output_length: 128000\n"
        "    supports_tools: true\n"
        "    supports_structured_output: true\n"
        "    supported_params: [max_tokens, stream, tools, tool_choice, reasoning_effort]\n"
        "    input_modalities: [text, image]\n"
        "    output_modalities: [text]\n"
        "    pricing:\n"
        "      prompt: '5.00'\n"
        "      completion: '30.00'\n"
        "      image: '0'\n"
        "      request: '0'\n"
        "      input_cache_reads: '5.00'\n"
        "      input_cache_writes: '0.00'\n"
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: ${CLI_PROXY_BASE_URL}\n"
        "        api_key: ${CLI_PROXY_API_KEY}\n"
        "        provider_model_id: gpt-5.5\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.setenv("CLI_PROXY_BASE_URL", "http://cliproxy.local/v1")
    monkeypatch.setenv("CLI_PROXY_API_KEY", "sk-test")

    router = FixedRouter()
    registry.register_from_models_yaml(router, p)

    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.dependency_overrides[optional_verify_api_key] = lambda: {
        "is_admin": True,
        "role": "admin",
        "user_id": "admin-user",
    }
    app.include_router(models.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")

    item = next(m for m in resp.json()["data"] if m["id"] == "gpt-5.5")
    assert item["owned_by"] == "openai"


@pytest.mark.asyncio
async def test_example_chat_is_public_but_unpriced_external_route_stays_restricted(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("EXAMPLE_UPSTREAM_BASE_URL", "http://example-provider:8351/v1")
    monkeypatch.setenv("EXAMPLE_UPSTREAM_API_KEY", "example-key")
    monkeypatch.setenv("EXAMPLE_UPSTREAM_MODEL", "example-upstream")

    router = FixedRouter()
    example_models = (
        Path(__file__).resolve().parents[5] / "distributions/example/config/models.json"
    )
    registry.register_from_models_yaml(router, example_models)

    remote_models = tmp_path / "remote-models.yaml"
    remote_models.write_text(
        "models:\n"
        "  - id: unconfigured-remote\n"
        "    name: Unconfigured Remote\n"
        "    provider: openai_compat\n"
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://provider.example.test/v1\n"
        "        api_key: test-key\n"
        "        provider_model_id: upstream-model\n"
    )
    registry.register_from_models_yaml(router, remote_models)

    assert router.routes["example-chat"].required_role == "free"
    assert router.routes["unconfigured-remote"].required_role == "pro"

    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v1/models")

    assert response.status_code == status.HTTP_200_OK
    visible_ids = {item["id"] for item in response.json()["data"]}
    assert "example-chat" in visible_ids
    assert "unconfigured-remote" not in visible_ids


@pytest.mark.asyncio
async def test_models_pricing_primary_config_behavior():
    router = FixedRouter()
    p_primary = {"prompt": "1", "completion": "2"}
    p_secondary = {"prompt": "9", "completion": "9"}
    a1 = _Adapter(_cfg(id="price", provider="p1"))
    a1.config.pricing = dict(p_primary)
    a2 = _Adapter(_cfg(id="price", provider="p2"))
    a2.config.pricing = dict(p_secondary)
    router.register_route("price", [(a1, 0.9), (a2, 0.1)])
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")
        data = resp.json()["data"]
        item = next(m for m in data if m["id"] == "price")
        assert item["pricing"] == p_primary


@pytest.mark.asyncio
async def test_a_catalog_priced_in_json_numbers_still_lists_every_model():
    """``"pricing": {"prompt": 0.5}`` is natural JSON, and the catalog check accepts it.

    The listing's pricing field is text, so one such model made /v1/models a
    500 for every caller, while inference went on billing it correctly.
    """
    router = FixedRouter()
    numeric = _Adapter(_cfg(id="numeric"))
    numeric.config.pricing = {"prompt": 0.5, "completion": 1.25, "input_cache_reads": 0}
    router.register_route("numeric", [(numeric, 1.0)])
    router.register_route("text", [(_Adapter(_cfg(id="text")), 1.0)])
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")

    assert resp.status_code == 200
    items = {item["id"]: item for item in resp.json()["data"]}
    assert set(items) == {"numeric", "text"}
    assert items["numeric"]["pricing"] == {
        "prompt": "0.5",
        "completion": "1.25",
        "input_cache_reads": "0",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (17, ("0.44", "1.32", "0.014")),
        (18, ("0.22", "0.66", "0.007")),
        (22, ("0.22", "0.66", "0.007")),
    ],
)
async def test_models_pricing_resolves_current_schedule_window(day, expected):
    router = FixedRouter()
    adapter = _Adapter(_cfg(id="scheduled-price", provider="deepseek"))
    adapter.config.pricing = {"prompt": "0.14", "completion": "0.28"}
    adapter.config.pricing_schedule = {
        "effective_at": "2026-08-16T16:00:00Z",
        "timezone": "UTC",
        "weekdays": [1, 2, 3, 4, 5],
        "excluded_dates": ["2026-08-18"],
        "default": {"prompt": "0.22", "completion": "0.66", "input_cache_reads": "0.007"},
        "windows": [
            {
                "start": "01:00",
                "end": "04:00",
                "pricing": {"prompt": "0.44", "completion": "1.32", "input_cache_reads": "0.014"},
            }
        ],
    }
    router.register_route("scheduled-price", [(adapter, 1.0)])
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)
    transport = ASGITransport(app=app)

    with req_ctx.push(pricing_time=dt.datetime(2026, 8, day, 2, tzinfo=dt.UTC)):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/v1/models")

    item = next(model for model in response.json()["data"] if model["id"] == "scheduled-price")
    assert (
        tuple(item["pricing"][key] for key in ("prompt", "completion", "input_cache_reads"))
        == expected
    )


@pytest.mark.asyncio
async def test_concurrent_model_requests_consistent(models_client: AsyncClient):
    tasks = [models_client.get("/v1/models") for _ in range(10)]
    results = await asyncio.gather(*tasks)
    first = results[0].json()
    assert all(r.json() == first for r in results)


# ---------------------------------------------------------------------------
# admin_only visibility tests
# ---------------------------------------------------------------------------


def _build_admin_app(user_ctx: dict | None) -> FastAPI:
    """Build a test app with one admin_only model and inject user_ctx."""
    from serving.servers.auth import optional_verify_api_key

    router_exec = FixedRouter()
    public = _Adapter(_cfg(id="public-model"))
    secret = _Adapter(_cfg(id="secret-model"))
    router_exec.register_route("public-model", [(public, 1.0)])
    router_exec.register_route("secret-model", [(secret, 1.0)], admin_only=True)

    app = FastAPI()
    app.state.services = AppServices(router=router_exec, db_logger=None)  # type: ignore[attr-defined]

    # Override the optional_verify_api_key dependency to return our test value
    app.dependency_overrides[optional_verify_api_key] = lambda: user_ctx
    app.include_router(models.router)
    return app


@pytest.mark.asyncio
async def test_admin_only_hidden_no_auth():
    """Admin-only route not listed when user_ctx is None (unauthenticated)."""
    app = _build_admin_app(user_ctx=None)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")
        assert resp.status_code == status.HTTP_200_OK
        ids = [m["id"] for m in resp.json()["data"]]
        assert "public-model" in ids
        assert "secret-model" not in ids


@pytest.mark.asyncio
async def test_admin_only_visible_to_admin():
    """Admin-only route listed when user_ctx has is_admin=True."""
    app = _build_admin_app(user_ctx={"is_admin": True, "role": "admin", "user_id": "admin-user"})
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")
        assert resp.status_code == status.HTTP_200_OK
        ids = [m["id"] for m in resp.json()["data"]]
        assert "public-model" in ids
        assert "secret-model" in ids


@pytest.mark.asyncio
async def test_models_runtime_visibility_override_hides_model_for_free_user():
    router = FixedRouter()
    visible = _Adapter(_cfg(id="visible-model"))
    hidden = _Adapter(_cfg(id="runtime-hidden-model"))
    router.register_route("visible-model", [(visible, 1.0)])
    router.register_route("runtime-hidden-model", [(hidden, 1.0)])

    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_logger=None,
        model_visibility_resolver=_VisibilityResolver({"runtime-hidden-model": "admin"}),
    )
    app.dependency_overrides[optional_verify_api_key] = lambda: {
        "authenticated": True,
        "role": "free",
        "user_id": "free-user",
    }
    app.include_router(models.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")

    assert resp.status_code == status.HTTP_200_OK
    ids = [m["id"] for m in resp.json()["data"]]
    assert "visible-model" in ids
    assert "runtime-hidden-model" not in ids


@pytest.mark.asyncio
async def test_models_runtime_visibility_override_uses_canonical_model_id_for_aliases():
    router = FixedRouter()
    aliased = _Adapter(_cfg(id="canonical-model"))
    router.register_route("alias-model", [(aliased, 1.0)], aliases=["secondary-alias"])

    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_logger=None,
        model_visibility_resolver=_VisibilityResolver({"canonical-model": "admin"}),
    )
    app.dependency_overrides[optional_verify_api_key] = lambda: {
        "authenticated": True,
        "role": "free",
        "user_id": "free-user",
    }
    app.include_router(models.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")

    assert resp.status_code == status.HTTP_200_OK
    ids = [m["id"] for m in resp.json()["data"]]
    assert "canonical-model" not in ids


@pytest.mark.asyncio
async def test_user_models_runtime_visibility_override_hides_model_for_free_user():
    router = FixedRouter()
    visible = _Adapter(_cfg(id="visible-model"))
    hidden = _Adapter(_cfg(id="runtime-hidden-model"))
    router.register_route("visible-model", [(visible, 1.0)])
    router.register_route("runtime-hidden-model", [(hidden, 1.0)])

    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_logger=None,
        model_visibility_resolver=_VisibilityResolver({"runtime-hidden-model": "admin"}),
    )
    app.dependency_overrides[get_current_user] = lambda: {
        "authenticated": True,
        "role": "free",
        "user_id": "free-user",
    }
    app.include_router(user_routes.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/user/models")

    assert resp.status_code == status.HTTP_200_OK
    ids = [m["id"] for m in resp.json()["data"]]
    assert "visible-model" in ids
    assert "runtime-hidden-model" not in ids


@pytest.mark.asyncio
async def test_user_models_excludes_disabled_models_for_user():
    router = FixedRouter()
    visible = _Adapter(_cfg(id="visible-model"))
    disabled = _Adapter(_cfg(id="disabled-model"))
    router.register_route("visible-model", [(visible, 1.0)])
    router.register_route("disabled-alias", [(disabled, 1.0)])

    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.dependency_overrides[get_current_user] = lambda: {
        "authenticated": True,
        "role": "free",
        "user_id": "free-user",
    }

    async def _get_op_store():
        store = type("Store", (), {})()
        store.get_user_preferences = AsyncMock(return_value={"disabled_models": ["disabled-model"]})
        return store

    from serving.servers.deps import get_operational_store

    app.dependency_overrides[get_operational_store] = _get_op_store
    app.include_router(user_routes.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/user/models")

    assert resp.status_code == status.HTTP_200_OK
    ids = [m["id"] for m in resp.json()["data"]]
    assert "visible-model" in ids
    assert "disabled-model" not in ids


@pytest.mark.asyncio
async def test_trial_user_sees_same_models_as_free():
    """Trial-role users must see the same model set as free-role users."""
    from serving.servers.auth import optional_verify_api_key

    router_exec = FixedRouter()
    public = _Adapter(_cfg(id="public-model"))
    router_exec.register_route("public-model", [(public, 1.0)])

    def _make_app(role: str) -> FastAPI:
        app = FastAPI()
        app.state.services = AppServices(router=router_exec, db_logger=None)  # type: ignore[attr-defined]
        app.dependency_overrides[optional_verify_api_key] = lambda: {"role": role}
        app.include_router(models.router)
        return app

    transport_free = ASGITransport(_make_app("free"))
    transport_trial = ASGITransport(_make_app("trial"))

    async with AsyncClient(transport=transport_free, base_url="http://test") as c:
        free_ids = [m["id"] for m in (await c.get("/v1/models")).json()["data"]]
    async with AsyncClient(transport=transport_trial, base_url="http://test") as c:
        trial_ids = [m["id"] for m in (await c.get("/v1/models")).json()["data"]]

    assert free_ids == trial_ids
    assert "public-model" in trial_ids


@pytest.mark.asyncio
async def test_models_tag_embedding_models_with_the_embeddings_feature():
    """Embedding models sit beside chat models with the same modality defaults.

    A client choosing a model for /v1/chat/completions has no other signal
    that an entry answers /v1/embeddings instead, so the catalog says so.
    """
    router = FixedRouter()
    router.register_route("chat-model", [(_Adapter(_cfg(id="chat-model")), 1.0)])
    embedding_cfg = _cfg(id="embed-model", provider="embedder")
    embedding_cfg.model_type = "embedding"
    embedding = _Adapter(embedding_cfg)
    router.register_embedding_route("embed-model", [(embedding, 1.0)], required_role="free")

    app = FastAPI(title="Models App")
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_logger=None,
        embedding_adapters={"embed-model": embedding},
    )
    app.include_router(models.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for path in ("/v1/models", "/models"):
            resp = await client.get(path)
            assert resp.status_code == status.HTTP_200_OK
            by_id = {item["id"]: item for item in resp.json()["data"]}
            assert by_id["embed-model"]["supported_features"] == ["embeddings"]
            assert "embeddings" not in by_id["chat-model"]["supported_features"]


@pytest.mark.asyncio
async def test_embedding_model_list_obeys_role_and_visibility_override():
    from serving.config.model_visibility import ModelVisibilityResolver
    from serving.servers.auth import optional_verify_api_key

    router = FixedRouter()
    embedding_cfg = _cfg(id="restricted-embed", provider="embedder")
    embedding_cfg.model_type = "embedding"
    embedding = _Adapter(embedding_cfg)
    router.register_embedding_route("restricted-embed", [(embedding, 1.0)], required_role="admin")
    store = type("Store", (), {})()
    store.get_model_visibility_override = AsyncMock(
        return_value={"model_id": "restricted-embed", "required_role": "free"}
    )
    resolver = ModelVisibilityResolver(store)

    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_logger=None,
        embedding_adapters={"restricted-embed": embedding},
        model_visibility_resolver=resolver,
    )
    app.dependency_overrides[optional_verify_api_key] = lambda: {"role": "free"}
    app.include_router(models.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/models")

    assert response.status_code == status.HTTP_200_OK
    assert [item["id"] for item in response.json()["data"]] == ["restricted-embed"]


@pytest.mark.asyncio
async def test_embedding_model_list_hides_admin_only_model_from_free_user():
    router = FixedRouter()
    embedding_cfg = _cfg(id="admin-embed", provider="embedder")
    embedding_cfg.model_type = "embedding"
    embedding = _Adapter(embedding_cfg)
    router.register_embedding_route("admin-embed", [(embedding, 1.0)], admin_only=True)

    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router,
        db_logger=None,
        embedding_adapters={"admin-embed": embedding},
    )
    app.dependency_overrides[optional_verify_api_key] = lambda: {"role": "free"}
    app.include_router(models.router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/models")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["data"] == []


@pytest.mark.asyncio
async def test_models_never_name_a_routes_lab_machine():
    """A lab route's machine is an admin's business: /v1/models says nothing of it."""
    router = FixedRouter()
    cloud = _Adapter(_cfg(id="batchy"))
    lab_cfg = _cfg(id="batchy", provider="labprov")
    lab_cfg.route_metadata = {"lab_machine": "lab-secret-box"}
    router.register_route("batchy", [(cloud, 1.0), (_Adapter(lab_cfg), 1.0)])
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")

    assert resp.status_code == status.HTTP_200_OK
    assert any(model["id"] == "batchy" for model in resp.json()["data"])
    assert "lab_machine" not in resp.text
    assert "lab-secret-box" not in resp.text


@pytest.mark.asyncio
async def test_a_model_is_described_by_a_route_interactive_requests_reach():
    """A lab route listed first does not lend the model its provider or media support."""
    router = FixedRouter()
    lab_cfg = _cfg(id="batchy", provider="labprov")
    lab_cfg.route_metadata = {"lab_machine": "lab-a"}
    lab_cfg.input_modalities = ["text", "image"]
    cloud_cfg = _cfg(id="batchy", provider="cloudprov")
    cloud_cfg.input_modalities = ["text"]
    router.register_route("batchy", [(_Adapter(lab_cfg), 1.0), (_Adapter(cloud_cfg), 1.0)])
    lab_only_cfg = _cfg(id="lab-only", provider="labprov")
    lab_only_cfg.route_metadata = {"lab_machine": "lab-a"}
    router.register_route("lab-only", [(_Adapter(lab_only_cfg), 1.0)])
    app = FastAPI()
    app.state.services = AppServices(router=router, db_logger=None)  # type: ignore[attr-defined]
    app.include_router(models.router)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models")

    assert resp.status_code == status.HTTP_200_OK
    listed = {model["id"]: model for model in resp.json()["data"]}
    assert listed["batchy"]["owned_by"] == "cloudprov"
    assert listed["batchy"]["input_modalities"] == ["text"]
    # A model with nothing but lab routes is still described by one.
    assert listed["lab-only"]["owned_by"] == "labprov"
