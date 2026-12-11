"""Finding the models a GPU server serves, against a real (local) HTTP upstream.

**Connect GPU server** asks the server for its model list (``GET <Base URL>/models``)
before anything is saved, so the administrator can pick the models to serve.
The request is the probe's sibling and keeps its guards: a Base URL that passes
``_validate_base_url`` and holds no ``?`` or ``#``, the connect-time address
guard, no redirect followed, a bounded read, and an answer quoted only as the
message of an API's error envelope, with the key masked.

The base-URL validator is replaced here by one that accepts this test's local
server only, except where a test is about the validator and the request together.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from fastapi import HTTPException

from serving.schemas_admin import DiscoveredProviderModel, DiscoverProviderModelsResponse
from serving.servers.routers.admin import provider_definitions, provider_routes
from tests.fixtures.admin_routes import AUTH

Handler = Callable[[web.Request], Any]

#: What vLLM answers for ``GET /v1/models``, one model.
VLLM_MODEL = {
    "id": "Qwen/Qwen3-8B",
    "object": "model",
    "created": 1765400000,
    "owned_by": "vllm",
    "root": "/models/Qwen3-8B",
    "parent": None,
    "max_model_len": 32768,
    "permission": [{"id": "modelperm-1", "allow_sampling": True}],
}


class Upstream:
    """A local server whose /v1/models the test scripts."""

    def __init__(self) -> None:
        self.handler: Handler = lambda request: web.json_response(
            {"object": "list", "data": [VLLM_MODEL]}
        )
        self.requests: list[dict[str, Any]] = []
        self.elsewhere_hits = 0
        self.base_url = ""

    async def _models(self, request: web.Request) -> Any:
        self.requests.append({"method": request.method, "headers": dict(request.headers)})
        return (
            await self.handler(request)
            if asyncio.iscoroutinefunction(self.handler)
            else self.handler(request)
        )

    async def _elsewhere(self, request: web.Request) -> web.Response:
        self.elsewhere_hits += 1
        return web.json_response({"data": [{"id": "internal-secret-model"}]})


@pytest_asyncio.fixture
async def upstream(monkeypatch) -> AsyncIterator[Upstream]:
    fake = Upstream()
    app = web.Application()
    app.router.add_get("/v1/models", fake._models)
    app.router.add_route("*", "/internal/models", fake._elsewhere)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    fake.base_url = f"http://127.0.0.1:{port}/v1"

    async def _accept_only_this_server(base_url: str) -> str:
        assert base_url.startswith(f"http://127.0.0.1:{port}"), base_url
        return base_url.rstrip("/")

    monkeypatch.setattr(provider_definitions, "_validate_base_url", _accept_only_this_server)
    try:
        yield fake
    finally:
        await runner.cleanup()


async def _discover(upstream: Upstream, **overrides: Any) -> DiscoverProviderModelsResponse:
    return await provider_definitions._discover_openai_compat_models(
        **{"default_base_url": upstream.base_url + "/", "api_key": " sk-test-key ", **overrides}
    )


async def _refused(upstream: Upstream, **overrides: Any) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        await _discover(upstream, **overrides)
    return caught.value


@pytest.mark.asyncio
async def test_a_model_list_names_each_model_and_nothing_else(upstream):
    result = await _discover(upstream)

    assert result == DiscoverProviderModelsResponse(
        base_url=upstream.base_url,
        models=[DiscoveredProviderModel(id="Qwen/Qwen3-8B", owned_by="vllm", context_length=32768)],
        truncated=False,
    )
    [sent] = upstream.requests
    assert sent["method"] == "GET"
    assert sent["headers"]["Authorization"] == "Bearer sk-test-key"  # stripped
    assert sent["headers"]["Accept"] == "application/json"


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", [None, "", "   "])
async def test_a_server_without_a_key_is_asked_without_one(upstream, api_key):
    """A self-hosted engine started without ``--api-key`` is asked without credentials."""
    assert [model.id for model in (await _discover(upstream, api_key=api_key)).models] == [
        "Qwen/Qwen3-8B"
    ]
    [sent] = upstream.requests
    assert "Authorization" not in sent["headers"]


@pytest.mark.asyncio
async def test_each_server_kind_reports_its_context_window_its_own_way(upstream):
    upstream.handler = lambda request: web.json_response(
        {
            "data": [
                {"id": "vllm-model", "max_model_len": 32768},
                {"id": "sglang-model", "context_length": 131072},
                {"id": "proxy-model", "context_window": 8192},
                {"id": "flag", "max_model_len": True, "context_window": 4096},
                {"id": "unbounded", "max_model_len": 10**12},
                {"id": "nonsense", "max_model_len": "32k", "context_length": 0},
                {"id": "ollama-model"},
            ]
        }
    )

    result = await _discover(upstream)

    assert [(model.id, model.context_length) for model in result.models] == [
        ("vllm-model", 32768),
        ("sglang-model", 131072),
        ("proxy-model", 8192),
        # A bool is not a context window; the next field that is one counts.
        ("flag", 4096),
        ("unbounded", None),
        ("nonsense", None),
        ("ollama-model", None),
    ]


#: What llama-server answers for ``GET /v1/models``: the context only in ``meta``.
LLAMA_SERVER_MODEL = {
    "id": "Qwen3-8B-Q4_K_M.gguf",
    "aliases": [],
    "tags": [],
    "object": "model",
    "created": 1765400000,
    "owned_by": "llamacpp",
    "meta": {
        "vocab_type": 2,
        "n_vocab": 151936,
        "n_ctx": 8192,
        "n_ctx_train": 40960,
        "n_embd": 4096,
        "n_params": 8190735360,
        "size": 5027783488,
        "ftype": 15,
    },
}


@pytest.mark.asyncio
async def test_llama_server_reports_the_context_a_request_gets(upstream):
    """``meta.n_ctx`` is one slot's context; ``n_ctx_train`` can be larger and is not read."""
    upstream.handler = lambda request: web.json_response(
        {
            "data": [
                LLAMA_SERVER_MODEL,
                {"id": "trained-only", "meta": {"n_ctx_train": 40960}},
                {"id": "flag", "meta": {"n_ctx": True}},
                {"id": "nonsense", "meta": {"n_ctx": "8k"}},
                {"id": "empty", "meta": {"n_ctx": 0}},
                {"id": "unbounded", "meta": {"n_ctx": 10**12}},
                {"id": "meta-not-an-object", "meta": [8192]},
                # A field at the top wins, as for any other server.
                {"id": "top-level-first", "context_length": 4096, "meta": {"n_ctx": 8192}},
            ]
        }
    )

    result = await _discover(upstream)

    assert [(model.id, model.owned_by, model.context_length) for model in result.models] == [
        ("Qwen3-8B-Q4_K_M.gguf", "llamacpp", 8192),
        ("trained-only", None, None),
        ("flag", None, None),
        ("nonsense", None, None),
        ("empty", None, None),
        ("unbounded", None, None),
        ("meta-not-an-object", None, None),
        ("top-level-first", None, 4096),
    ]


@pytest.mark.asyncio
async def test_a_lora_adapter_runs_in_its_base_models_context(upstream):
    """vLLM and SGLang list an adapter with ``max_model_len: null`` and its base as ``parent``."""
    base = {**VLLM_MODEL, "id": "Qwen/Qwen3-8B"}
    upstream.handler = lambda request: web.json_response(
        {
            "data": [
                # Listed before its base model: the order does not matter.
                {"id": "early-lora", "max_model_len": None, "parent": "Qwen/Qwen3-8B"},
                base,
                {
                    "id": "sql-lora",
                    "object": "model",
                    "owned_by": "vllm",
                    "root": "/loras/sql",
                    "parent": "Qwen/Qwen3-8B",
                    "max_model_len": None,
                },
                {"id": "own-window", "max_model_len": 4096, "parent": "Qwen/Qwen3-8B"},
                {"id": "unlisted-parent", "max_model_len": None, "parent": "Qwen/Qwen3-32B"},
                {"id": "parent-without-one", "parent": "unlisted-parent"},
                {"id": "parent-not-a-name", "parent": {"id": "Qwen/Qwen3-8B"}},
            ]
        }
    )

    result = await _discover(upstream)

    assert [(model.id, model.context_length) for model in result.models] == [
        ("early-lora", 32768),
        ("Qwen/Qwen3-8B", 32768),
        ("sql-lora", 32768),
        ("own-window", 4096),
        ("unlisted-parent", None),
        # Only a window the list reports for the parent itself is taken.
        ("parent-without-one", None),
        ("parent-not-a-name", None),
    ]


@pytest.mark.asyncio
async def test_entries_without_a_usable_id_are_skipped_and_repeats_listed_once(upstream):
    upstream.handler = lambda request: web.json_response(
        {
            "data": [
                "not-an-entry",
                {"owned_by": "nobody"},
                {"id": 42},
                {"id": "   "},
                {"id": "two\nlines"},
                {"id": "x" * (provider_definitions.MAX_DISCOVERED_MODEL_ID_CHARS + 1)},
                {"id": "  meta-llama/Llama-3.1-8B-Instruct ", "owned_by": " sglang\n"},
                {"id": "meta-llama/Llama-3.1-8B-Instruct", "owned_by": "repeat"},
                {"id": "owner-is-not-text", "owned_by": {"org": "lab"}},
                {"id": "long-owner", "owned_by": "o" * 500},
            ]
        }
    )

    result = await _discover(upstream)

    assert [(model.id, model.owned_by) for model in result.models] == [
        ("meta-llama/Llama-3.1-8B-Instruct", "sglang"),
        ("owner-is-not-text", None),
        ("long-owner", "o" * provider_definitions.MAX_OWNED_BY_CHARS),
    ]


@pytest.mark.asyncio
async def test_an_id_that_could_show_as_another_is_skipped_and_an_owner_loses_such_characters(
    upstream,
):
    """Control and format characters (Unicode Cc and Cf) can make one id look like another.

    ``gpt\\u202e-4o`` shows its tail reversed and ``gpt\\u200b-4o`` as ``gpt-4o``.
    A lone surrogate (Cs) cannot be sent in a UTF-8 answer at all.
    """
    upstream.handler = lambda request: web.json_response(
        {
            "data": [
                {"id": "gpt\u202e-4o"},  # right-to-left override
                {"id": "gpt\u200b-4o"},  # zero-width space
                {"id": "\ufeffgpt-4o"},  # byte order mark
                {"id": "gpt\u2060-4o"},  # word joiner
                {"id": "gpt\x1b[8m-4o"},  # escape
                {"id": "gpt\x85-4o"},  # next line, a C1 control
                {"id": "gpt\x9b-4o"},  # control sequence introducer, C1
                {"id": "gpt\ud800-4o"},  # lone surrogate
                {"id": "gpt-4o", "owned_by": "a\x01b\u200bc\u202ed\x7fe\udfff"},
                {"id": "line-break", "owned_by": "team\nlab\t"},
                {"id": "nothing-left", "owned_by": "\u200b\u202e\x01"},
            ]
        }
    )

    result = await _discover(upstream)

    assert [(model.id, model.owned_by) for model in result.models] == [
        ("gpt-4o", "abcde"),
        # A line break or tab reads as a space, as in any one-line text.
        ("line-break", "team lab"),
        ("nothing-left", None),
    ]


@pytest.mark.asyncio
async def test_a_list_holding_a_lone_surrogate_still_answers_with_the_rest(admin_client, upstream):
    """Through the endpoint: such an id, returned, would turn the whole answer into a 500."""
    client, _op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    upstream.handler = lambda request: web.json_response(
        {"data": [{"id": "broken\ud800"}, {"id": "Qwen/Qwen3-8B", "owned_by": "lab\udfff"}]}
    )

    response = await client.post(
        "/admin/provider-definitions/discover",
        json={"default_base_url": upstream.base_url},
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json()["models"] == [
        {"id": "Qwen/Qwen3-8B", "owned_by": "lab", "context_length": None}
    ]


@pytest.mark.asyncio
async def test_a_long_list_is_cut_and_says_so(upstream, monkeypatch):
    monkeypatch.setattr(provider_definitions, "MAX_DISCOVERED_MODELS", 2)
    upstream.handler = lambda request: web.json_response(
        {"data": [{"id": "a"}, {"id": "a"}, {"id": "b"}, {"id": "c"}]}
    )

    result = await _discover(upstream)

    assert [model.id for model in result.models] == ["a", "b"]
    assert result.truncated is True


@pytest.mark.asyncio
async def test_a_list_of_exactly_the_limit_is_not_cut(upstream, monkeypatch):
    monkeypatch.setattr(provider_definitions, "MAX_DISCOVERED_MODELS", 2)
    upstream.handler = lambda request: web.json_response(
        {"data": [{"id": "a"}, {"id": "b"}, {"id": "b"}]}
    )

    result = await _discover(upstream)

    assert [model.id for model in result.models] == ["a", "b"]
    assert result.truncated is False


@pytest.mark.asyncio
async def test_an_empty_list_is_an_answer(upstream):
    upstream.handler = lambda request: web.json_response({"object": "list", "data": []})

    assert (await _discover(upstream)).models == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "api_key", "says"),
    [
        (401, "sk-test-key", "Authentication failed. Check the API key."),
        (403, "sk-test-key", "Authentication failed. Check the API key."),
        (401, None, "The server asks for an API key. Enter the key it was started with."),
        (
            404,
            "sk-test-key",
            "The server lists no models at this Base URL. Check that it is the server's "
            "OpenAI-compatible API, usually ending in /v1.",
        ),
        (500, "sk-test-key", "The server answered HTTP 500."),
    ],
)
async def test_an_error_status_says_what_to_fix(upstream, status, api_key, says):
    upstream.handler = lambda request: web.json_response(
        {"error": {"message": "upstream said no"}}, status=status
    )

    refused = await _refused(upstream, api_key=api_key)

    assert refused.status_code == 400
    assert refused.detail == f"{says} Server said: upstream said no"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "root:x:0:0:root:/root:/bin/bash\ninternal-admin-token=abc123",
        "<html><body>Jenkins dashboard: build secret abc123</body></html>",
        '{"detail": "internal service abc123"}',
    ],
)
async def test_an_error_body_that_is_not_an_openai_error_is_never_echoed(upstream, body):
    """The request may reach a service that is not an inference API: its answer stays private."""
    upstream.handler = lambda request: web.Response(status=500, text=body)

    refused = await _refused(upstream)

    assert refused.detail == "The server answered HTTP 500."


@pytest.mark.asyncio
async def test_an_echoed_api_key_is_masked(upstream):
    upstream.handler = lambda request: web.json_response(
        {"error": {"message": "Incorrect API key provided: sk-test-key"}}, status=401
    )

    refused = await _refused(upstream)

    assert "sk-test-key" not in refused.detail
    assert refused.detail.endswith("Incorrect API key provided: ***")


@pytest.mark.asyncio
async def test_a_redirect_is_never_followed(upstream):
    """A public host must not be able to send the request to an internal address."""
    upstream.handler = lambda request: web.HTTPFound(
        location=upstream.base_url.replace("/v1", "/internal") + "/models"
    )

    refused = await _refused(upstream)

    assert upstream.elsewhere_hits == 0
    assert refused.detail == (
        "The server answered with a redirect (HTTP 302), which is not followed. "
        "Use the Base URL it redirects to."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "not json abc123",
        '["abc123"]',
        '{"data": {"id": "abc123"}}',
        '{"models": [{"name": "abc123"}]}',
        # Nested deeper than the JSON parser goes, which raises RecursionError.
        pytest.param("[" * 20_000 + "abc123", id="nested-deeper-than-the-parser"),
    ],
)
async def test_an_answer_that_is_not_a_model_list_is_refused_unquoted(upstream, body):
    upstream.handler = lambda request: web.Response(text=body)

    refused = await _refused(upstream)

    assert refused.status_code == 400
    assert refused.detail == (
        "The server did not answer with a model list. Check that the Base URL is its "
        "OpenAI-compatible API, usually ending in /v1."
    )


@pytest.mark.asyncio
async def test_a_list_larger_than_the_limit_is_refused(upstream, monkeypatch):
    monkeypatch.setattr(provider_definitions, "MAX_MODEL_LIST_BYTES", 2048)
    upstream.handler = lambda request: web.Response(
        text=json.dumps({"data": [{"id": f"model-{n}"} for n in range(500)]})
    )

    refused = await _refused(upstream)

    assert refused.detail == "The server's model list is larger than 2 KiB."


@pytest.mark.asyncio
async def test_a_slow_server_times_out(upstream, monkeypatch):
    monkeypatch.setattr(provider_definitions, "DISCOVER_TIMEOUT_SEC", 0.2)

    async def _slow(request: web.Request) -> web.Response:
        await asyncio.sleep(2)
        return web.json_response({"data": []})

    upstream.handler = _slow

    refused = await _refused(upstream)

    assert refused.status_code == 400
    assert refused.detail.startswith("The server did not answer within")


@pytest.mark.asyncio
async def test_an_unreachable_server_is_a_400(upstream, monkeypatch):
    async def _closed_port(base_url: str) -> str:
        return "http://127.0.0.1:1/v1"

    monkeypatch.setattr(provider_definitions, "_validate_base_url", _closed_port)

    refused = await _refused(upstream)

    assert refused.status_code == 400
    assert refused.detail.startswith("Finding the server's models failed:")


@pytest.mark.asyncio
async def test_a_base_url_that_names_the_chat_endpoint_is_refused(upstream):
    refused = await _refused(upstream, default_base_url=upstream.base_url + "/chat/completions")

    assert refused.status_code == 422
    assert upstream.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["?", "#", "/?", "?#", "?x=1", "#/models"])
async def test_a_base_url_with_a_query_or_fragment_is_refused_before_any_request(upstream, suffix):
    """``/v1?`` would ask for ``/v1?/models``: ``/v1``, with the path as its query."""
    refused = await _refused(upstream, default_base_url=upstream.base_url + suffix)

    assert (refused.status_code, refused.detail) == (
        422,
        "base_url must not include a query or fragment",
    )
    assert upstream.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    [
        "http://10.20.30.40:8000/v1?",
        "http://10.20.30.40:8000/v1#",
        # Refused by the shared validator too, and told the same way here.
        "http://10.20.30.40:8000/v1?key=x",
    ],
)
async def test_the_endpoint_refuses_a_base_url_with_a_query_or_fragment(admin_client, base_url):
    client, _op_store, _route_executor, _fake_routewise, _verify_mock = admin_client

    response = await client.post(
        "/admin/provider-definitions/discover",
        json={"default_base_url": base_url},
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "base_url must not include a query or fragment"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    ["http://169.254.169.254/v1", "http://metadata.google.internal/v1", "ftp://gpu.example/v1"],
)
async def test_a_base_url_the_validator_refuses_is_never_asked(base_url):
    with pytest.raises(HTTPException) as caught:
        await provider_definitions._discover_openai_compat_models(
            default_base_url=base_url, api_key=None
        )

    assert caught.value.status_code == 422


@pytest.mark.asyncio
async def test_a_name_that_rebinds_to_cloud_metadata_after_validation_is_refused(monkeypatch):
    """Validated while it answers 10.1.2.3, connected after it answers 169.254.169.254.

    The real validator runs here. It resolves the name once and accepts it; the
    request's connection resolves it again, and the connect-time guard refuses
    the new answer before a socket is opened.
    """
    lookups: list[str] = []

    def rebinding_getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        address = "10.1.2.3" if len(lookups) == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 80))]

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", rebinding_getaddrinfo)
    # Were the guard missing, fail on a timeout rather than wait out the default.
    monkeypatch.setattr(provider_definitions, "DISCOVER_TIMEOUT_SEC", 2.0)

    with pytest.raises(HTTPException) as caught:
        await provider_definitions._discover_openai_compat_models(
            default_base_url="http://rebind.example/v1", api_key="sk-test-key"
        )

    assert caught.value.status_code == 400
    assert caught.value.detail == (
        "Finding the server's models failed: this deployment does not allow connections "
        "to the provider's address."
    )
    assert "169.254" not in caught.value.detail
    assert lookups == ["rebind.example", "rebind.example"]


@pytest.mark.asyncio
async def test_the_endpoint_sends_only_the_typed_key_and_saves_nothing(admin_client, monkeypatch):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    found = DiscoverProviderModelsResponse(
        base_url="http://10.20.30.40:8000/v1",
        models=[DiscoveredProviderModel(id="Qwen/Qwen3-8B", context_length=32768)],
    )
    discover = AsyncMock(return_value=found)
    monkeypatch.setattr(provider_definitions, "_discover_openai_compat_models", discover)

    response = await client.post(
        "/admin/provider-definitions/discover",
        json={"default_base_url": "http://10.20.30.40:8000/v1", "api_key": None},
        headers=AUTH,
    )

    assert response.status_code == 200, response.text
    assert response.json() == found.model_dump()
    discover.assert_awaited_once_with(default_base_url="http://10.20.30.40:8000/v1", api_key=None)
    op_store.create_audit_log.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_endpoint_is_for_administrators_only(admin_client, monkeypatch):
    client, _op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    discover = AsyncMock()
    monkeypatch.setattr(provider_definitions, "_discover_openai_compat_models", discover)

    response = await client.post(
        "/admin/provider-definitions/discover",
        json={"default_base_url": "http://10.20.30.40:8000/v1"},
        headers={"Authorization": "Bearer not-the-admin-token"},
    )

    assert response.status_code in {401, 403}
    discover.assert_not_awaited()
