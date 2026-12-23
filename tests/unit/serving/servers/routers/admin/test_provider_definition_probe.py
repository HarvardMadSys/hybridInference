"""The provider-definition probe against a real (local) HTTP upstream.

Before an admin saves a custom provider, ``_probe_openai_compat`` streams one
short chat completion from it. The route tests replace the probe wholesale, so
none of this had run: how it reads the stream, what it reports for each kind
of failure, and that it never follows a redirect -- a validated public host
must not be able to 302 the probe to an internal address, past
``_validate_base_url``'s IP checks.

The base-URL validator is replaced here by one that accepts this test's local
server only, except where a test is about the validator and the probe together.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from fastapi import HTTPException

from serving.servers.routers.admin import provider_definitions, provider_routes
from tests.fixtures.admin_routes import AUTH

pytestmark = pytest.mark.asyncio

Handler = Callable[[web.Request], Any]


def _sse(*events: dict[str, Any] | str) -> bytes:
    lines = []
    for event in events:
        data = event if isinstance(event, str) else json.dumps(event)
        lines.append(f"data: {data}\n\n")
    return "".join(lines).encode()


def _delta(content: str) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": {"content": content}}]}


class Upstream:
    """A local server whose /v1/chat/completions the test scripts."""

    def __init__(self) -> None:
        self.handler: Handler = lambda request: web.Response(status=500)
        self.requests: list[dict[str, Any]] = []
        self.elsewhere_hits = 0
        self.base_url = ""

    async def _chat(self, request: web.Request) -> Any:
        self.requests.append({"headers": dict(request.headers), "body": await request.json()})
        return (
            await self.handler(request)
            if asyncio.iscoroutinefunction(self.handler)
            else self.handler(request)
        )

    async def _elsewhere(self, request: web.Request) -> web.Response:
        self.elsewhere_hits += 1
        return web.Response(body=_sse(_delta("internal secret"), "[DONE]"))


@pytest_asyncio.fixture
async def upstream(monkeypatch) -> AsyncIterator[Upstream]:
    fake = Upstream()
    app = web.Application()
    app.router.add_post("/v1/chat/completions", fake._chat)
    app.router.add_route("*", "/internal/chat/completions", fake._elsewhere)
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


async def _probe(upstream: Upstream, **overrides: Any):
    return await provider_definitions._probe_openai_compat(
        **{
            "default_base_url": upstream.base_url,
            "api_key": " sk-test-key ",
            "probe_model_id": " probe-model ",
            **overrides,
        }
    )


async def _refused(upstream: Upstream, **overrides: Any) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        await _probe(upstream, **overrides)
    return caught.value


async def test_a_streaming_answer_reports_its_latency_and_preview(upstream):
    upstream.handler = lambda request: web.Response(
        body=_sse({"choices": []}, _delta("Hello"), _delta(" there"), "[DONE]"),
        content_type="text/event-stream",
    )

    result = await _probe(upstream)

    assert result.preview == "Hello there"
    assert result.first_event_ttft_ms is not None
    assert result.first_content_ttft_ms is not None
    assert result.first_event_ttft_ms <= result.first_content_ttft_ms
    [sent] = upstream.requests
    assert sent["headers"]["Authorization"] == "Bearer sk-test-key"  # stripped
    assert sent["body"]["model"] == "probe-model"
    assert sent["body"]["stream"] is True


async def test_the_preview_is_one_line_of_at_most_160_characters(upstream):
    upstream.handler = lambda request: web.Response(
        body=_sse(_delta("a\x00b\n\n  c " * 10), _delta("x" * 400), "[DONE]")
    )

    result = await _probe(upstream)

    assert result.preview is not None
    assert len(result.preview) <= 160
    assert "\x00" not in result.preview and "\n" not in result.preview
    assert result.preview.startswith("ab c ab c")


@pytest.mark.parametrize(
    "data",
    [b"[]", b"null", b"1", b'"text"', b"\xff{}", b"[" * 100_000, b"9" * 5000, b"not json"],
    ids=["array", "null", "number", "string", "not-utf8", "nested", "long-integer", "not-json"],
)
async def test_an_event_that_is_no_json_object_is_skipped(upstream, data):
    upstream.handler = lambda request: web.Response(
        body=b"data: " + data + b"\n\n" + _sse(_delta("Hello"), "[DONE]")
    )

    assert (await _probe(upstream)).preview == "Hello"


async def test_a_lone_surrogate_is_left_out_of_the_preview(upstream):
    """No UTF-8 answer can carry one: kept, it would turn the probe's answer into a 500."""
    upstream.handler = lambda request: web.Response(body=_sse(_delta("hi\ud800 there"), "[DONE]"))

    assert (await _probe(upstream)).preview == "hi there"


@pytest.mark.parametrize(
    ("delta", "shown"),
    [
        ({"reasoning_content": "thinking"}, "thinking"),  # SGLang, llama-server
        ({"reasoning": "thinking"}, "thinking"),  # vLLM, Ollama
        ({"thinking": "thinking"}, "thinking"),
        # Read in the adapter's order: the answer, then each reasoning field.
        ({"content": "answer", "reasoning": "thinking"}, "answer"),
        ({"content": "", "reasoning_content": "first", "reasoning": "second"}, "first"),
        ({"reasoning_content": ["not", "text"], "reasoning": "thinking"}, "thinking"),
    ],
)
async def test_reasoning_counts_as_an_answer_under_each_name_engines_give_it(
    upstream, delta, shown
):
    upstream.handler = lambda request: web.Response(
        body=_sse({"choices": [{"index": 0, "delta": delta}]}, "[DONE]")
    )

    result = await _probe(upstream)

    assert result.preview == shown
    assert result.first_content_ttft_ms is not None


#: A thinking model cut off at the probe's 64 tokens, as vLLM streams it: the
#: role with empty content, then reasoning alone.
VLLM_REASONING_ONLY = [
    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
    {"choices": [{"index": 0, "delta": {"reasoning": "Okay, the user"}}]},
    {"choices": [{"index": 0, "delta": {"reasoning": " says hello."}, "finish_reason": "length"}]},
]
#: The same from Ollama, which sends an empty content beside each piece of reasoning.
OLLAMA_REASONING_ONLY = [
    {
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": "", "reasoning": "Okay, the user"},
            }
        ]
    },
    {"choices": [{"index": 0, "delta": {"content": "", "reasoning": " says hello."}}]},
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]},
]


@pytest.mark.parametrize(
    "events", [VLLM_REASONING_ONLY, OLLAMA_REASONING_ONLY], ids=["vllm", "ollama"]
)
async def test_a_stream_that_only_reasons_shows_its_reasoning(upstream, events):
    upstream.handler = lambda request: web.Response(
        body=_sse(*events, "[DONE]"), content_type="text/event-stream"
    )

    result = await _probe(upstream)

    assert result.preview == "Okay, the user says hello."
    assert result.first_event_ttft_ms is not None
    assert result.first_content_ttft_ms is not None


@pytest.mark.parametrize(
    ("status", "says"),
    [
        (401, "Authentication failed. Check the API key."),
        (403, "Authentication failed. Check the API key."),
        (
            404,
            "The server does not serve this model, or has no chat endpoint at this Base URL "
            "(usually ending in /v1).",
        ),
        (500, "Provider probe failed with HTTP 500"),
    ],
)
async def test_an_error_status_says_what_to_fix(upstream, status, says):
    upstream.handler = lambda request: web.Response(
        status=status, text='{"error": "upstream said no"}'
    )

    refused = await _refused(upstream)

    assert refused.status_code == 400
    assert refused.detail.startswith(says)
    assert "upstream said no" in refused.detail


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (
            {
                "error": {
                    "message": "The model `probe-model` does not exist.",
                    "type": "NotFoundError",
                    "param": "model",
                    "code": 404,
                }
            },
            "The model `probe-model` does not exist.",
        ),
        (
            {
                "error": {
                    "message": 'model "probe-model" not found, try pulling it first',
                    "type": "not_found_error",
                }
            },
            'model "probe-model" not found, try pulling it first',
        ),
    ],
    ids=["vllm", "ollama"],
)
async def test_a_model_the_server_does_not_serve_is_named_as_the_likely_cause(upstream, body, said):
    """vLLM and Ollama answer a model they do not serve with 404.

    That is the likeliest 404 here: a Base URL that names the chat endpoint is
    refused before any request is sent.
    """
    upstream.handler = lambda request: web.json_response(body, status=404)

    refused = await _refused(upstream)

    assert refused.detail == (
        "The server does not serve this model, or has no chat endpoint at this Base URL "
        f"(usually ending in /v1). Provider said: {said}"
    )


async def test_a_redirect_is_never_followed(upstream):
    """A public host must not be able to send the probe to an internal address."""
    upstream.handler = lambda request: web.HTTPFound(
        location=upstream.base_url.replace("/v1", "/internal") + "/chat/completions"
    )

    refused = await _refused(upstream)

    assert upstream.elsewhere_hits == 0
    assert refused.detail.startswith("Provider answered with a redirect (HTTP 302)")
    # Where it pointed is not shown: it may name an internal address.
    assert "/internal" not in refused.detail


@pytest.mark.parametrize(
    "body",
    [
        "root:x:0:0:root:/root:/bin/bash\ninternal-admin-token=abc123",
        "<html><body>Jenkins dashboard: build secret abc123</body></html>",
        '{"AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "abc123"}',
        '{"detail": "internal service abc123"}',
        '["abc123"]',
        # Nested deeper than the JSON parser goes, which raises RecursionError.
        pytest.param("[" * 20_000 + "abc123", id="nested-deeper-than-the-parser"),
    ],
)
async def test_a_body_that_is_not_an_openai_error_is_never_echoed(upstream, body):
    """The probe may reach a service that is not an inference API: its answer stays private."""
    upstream.handler = lambda request: web.Response(status=500, text=body)

    refused = await _refused(upstream)

    assert refused.detail == "Provider probe failed with HTTP 500."
    assert "abc123" not in refused.detail


@pytest.mark.parametrize(
    "body",
    [
        '{"error": {"message": "model probe-model does not exist", "type": "invalid_request"}}',
        '{"object": "error", "message": "model probe-model does not exist", "code": 404}',
    ],
)
async def test_an_openai_error_message_is_quoted(upstream, body):
    upstream.handler = lambda request: web.Response(status=400, text=body)

    refused = await _refused(upstream)

    assert refused.detail == (
        "Provider probe failed with HTTP 400. Provider said: model probe-model does not exist"
    )


async def test_an_echoed_api_key_is_masked(upstream):
    upstream.handler = lambda request: web.json_response(
        {"error": {"message": "Incorrect API key provided: sk-test-key"}}, status=401
    )

    refused = await _refused(upstream)

    assert "sk-test-key" not in refused.detail
    assert refused.detail.endswith("Incorrect API key provided: ***")


async def test_a_non_streaming_answer_is_refused(upstream):
    upstream.handler = lambda request: web.json_response(
        {"choices": [{"message": {"content": "not a stream"}}]}
    )

    refused = await _refused(upstream)

    assert refused.detail == "Provider did not return a streaming response."


async def test_a_stream_that_ends_without_done_still_reports(upstream):
    upstream.handler = lambda request: web.Response(body=_sse(_delta("partial")))

    assert (await _probe(upstream)).preview == "partial"


async def test_a_stream_past_the_read_limit_is_refused(upstream, monkeypatch):
    """One line without end is not buffered until the timeout: the read stops at the limit."""
    monkeypatch.setattr(provider_definitions, "MAX_PROBE_STREAM_BYTES", 4096)
    upstream.handler = lambda request: web.Response(
        body=b"data: " + b"x" * 64 * 1024, content_type="text/event-stream"
    )

    refused = await _refused(upstream)

    assert (
        refused.detail == "Provider streamed more than 4 KiB without finishing the probe's answer."
    )


async def test_a_slow_provider_times_out(upstream, monkeypatch):
    monkeypatch.setattr(provider_definitions, "PROBE_TIMEOUT_SEC", 0.2)

    async def _slow(request: web.Request) -> web.Response:
        await asyncio.sleep(2)
        return web.Response(body=_sse("[DONE]"))

    upstream.handler = _slow

    refused = await _refused(upstream)

    assert refused.detail == "Probe timed out. Check provider availability or model id."


async def test_an_unreachable_provider_is_a_400(upstream, monkeypatch):
    async def _closed_port(base_url: str) -> str:
        return "http://127.0.0.1:1/v1"

    monkeypatch.setattr(provider_definitions, "_validate_base_url", _closed_port)

    refused = await _refused(upstream)

    assert refused.status_code == 400
    assert refused.detail.startswith("Provider probe failed:")


async def test_a_blank_model_is_refused_before_any_request(upstream):
    refused = await _refused(upstream, probe_model_id=" ")

    assert (refused.status_code, refused.detail) == (422, "probe_model_id must not be blank")
    assert upstream.requests == []


@pytest.mark.parametrize("api_key", [None, "", "   "])
async def test_a_server_without_a_key_is_probed_without_one(upstream, api_key):
    """A self-hosted engine started without ``--api-key`` is asked without credentials."""
    upstream.handler = lambda request: web.Response(body=_sse(_delta("hi"), "[DONE]"))

    assert (await _probe(upstream, api_key=api_key)).preview == "hi"
    [sent] = upstream.requests
    assert "Authorization" not in sent["headers"]


async def test_a_server_that_wants_a_key_says_so_when_none_was_given(upstream):
    upstream.handler = lambda request: web.Response(status=401)

    refused = await _refused(upstream, api_key=None)

    assert refused.status_code == 400
    assert refused.detail == "The server asks for an API key. Enter the key it was started with."


async def test_a_base_url_that_already_names_the_endpoint_is_refused(upstream):
    refused = await _refused(upstream, default_base_url=upstream.base_url + "/chat/completions/")

    assert refused.status_code == 422
    assert upstream.requests == []


#: How a server Base URL holding ``?`` or ``#`` is refused, whatever follows it.
_QUERY_OR_FRAGMENT = "base_url must not include a query or fragment"


@pytest.mark.parametrize("suffix", ["?", "#", "/?", "?#", "?x=1", "#/chat/completions"])
async def test_a_base_url_with_a_query_or_fragment_is_refused_before_any_request(upstream, suffix):
    """``/v1?`` would post to ``/v1?/chat/completions``: ``/v1``, with the path as its query."""
    refused = await _refused(upstream, default_base_url=upstream.base_url + suffix)

    assert (refused.status_code, refused.detail) == (422, _QUERY_OR_FRAGMENT)
    assert upstream.requests == []


async def test_verify_refuses_a_base_url_with_a_query_or_fragment(admin_client):
    client, _op_store, _route_executor, _fake_routewise, _verify_mock = admin_client

    response = await client.post(
        "/admin/provider-definitions/verify",
        json={"default_base_url": "http://10.20.30.40:8000/v1#", "probe_model_id": "m"},
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": _QUERY_OR_FRAGMENT}


async def test_adding_a_server_refuses_a_bare_question_mark_before_anything_else(
    admin_client, monkeypatch
):
    """Refused like any other Base URL: before the confirmation is asked for or audited."""
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_definition = AsyncMock(return_value=None)
    op_store.upsert_provider_definition = AsyncMock()
    probe = AsyncMock()
    monkeypatch.setattr(provider_definitions, "_probe_openai_compat", probe)

    response = await client.post(
        "/admin/provider-definitions",
        json={
            "provider": "gpu-lab",
            "display_name": "GPU lab",
            "adapter_kind": "openai_compat",
            "default_base_url": "http://10.20.30.40:8000/v1?",
            "probe_model_id": "Qwen/Qwen3-8B",
        },
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": _QUERY_OR_FRAGMENT}
    probe.assert_not_awaited()
    op_store.upsert_provider_definition.assert_not_awaited()
    op_store.create_audit_log.assert_not_awaited()


async def test_moving_a_server_refuses_a_bare_fragment_before_anything_else(
    admin_client, monkeypatch
):
    client, op_store, _route_executor, _fake_routewise, _verify_mock = admin_client
    op_store.get_provider_definition = AsyncMock(
        return_value=SimpleNamespace(
            provider="gpu-lab",
            display_name="GPU lab",
            adapter_kind="openai_compat",
            default_base_url="http://10.20.30.40:8000/v1",
            status="active",
        )
    )
    op_store.upsert_provider_definition = AsyncMock()
    probe = AsyncMock()
    monkeypatch.setattr(provider_definitions, "_probe_openai_compat", probe)

    response = await client.patch(
        "/admin/provider-definitions/gpu-lab",
        json={"default_base_url": "http://10.20.30.41:8000/v1#", "probe_model_id": "m"},
        headers=AUTH,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": _QUERY_OR_FRAGMENT}
    probe.assert_not_awaited()
    op_store.upsert_provider_definition.assert_not_awaited()


async def test_a_name_that_rebinds_to_cloud_metadata_after_validation_is_refused(monkeypatch):
    """Validated while it answers 10.1.2.3, connected after it answers 169.254.169.254.

    The real validator runs here. It resolves the name once and accepts it; the
    probe's connection resolves it again, and the connect-time guard refuses the
    new answer before a socket is opened.
    """
    lookups: list[str] = []

    def rebinding_getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        address = "10.1.2.3" if len(lookups) == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 80))]

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", rebinding_getaddrinfo)
    # Were the guard missing, fail on a timeout rather than wait out the default.
    monkeypatch.setattr(provider_definitions, "PROBE_TIMEOUT_SEC", 2.0)

    with pytest.raises(HTTPException) as caught:
        await provider_definitions._probe_openai_compat(
            default_base_url="http://rebind.example/v1",
            api_key="sk-test-key",
            probe_model_id="probe-model",
        )

    assert caught.value.status_code == 400
    assert caught.value.detail == (
        "Provider probe failed: this deployment does not allow connections to the "
        "provider's address."
    )
    # The client library's text, which names the resolved address, is not shown.
    assert "169.254" not in caught.value.detail
    assert lookups == ["rebind.example", "rebind.example"]


@pytest.mark.parametrize(
    "address",
    ["::169.254.169.254", "64:ff9b::a9fe:a9fe", "64:ff9b::169.254.0.23", "2002:a9fe:a9fe::1"],
)
async def test_a_name_that_rebinds_to_embedded_metadata_is_refused(monkeypatch, address):
    """IPv4 carried in IPv6 reaches the metadata endpoint all the same."""
    lookups: list[str] = []

    def rebinding_getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        if len(lookups) == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port or 80))]
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port or 80, 0, 0))]

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", rebinding_getaddrinfo)
    monkeypatch.setattr(provider_definitions, "PROBE_TIMEOUT_SEC", 2.0)

    with pytest.raises(HTTPException) as caught:
        await provider_definitions._probe_openai_compat(
            default_base_url="http://rebind.example/v1",
            api_key="sk-test-key",
            probe_model_id="probe-model",
        )

    assert caught.value.status_code == 400
    assert "does not allow connections" in caught.value.detail


async def test_private_upstreams_switched_off_refuse_a_rebind_to_loopback(monkeypatch):
    """With ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS=0 the connect-time guard refuses loopback too."""
    from serving.utils import admin_upstreams

    monkeypatch.setattr(admin_upstreams, "private_upstreams_allowed", lambda: False)
    lookups: list[str] = []

    def rebinding_getaddrinfo(host, port, *args, **kwargs):
        lookups.append(host)
        address = "93.184.216.34" if len(lookups) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 80))]

    monkeypatch.setattr(provider_routes.socket, "getaddrinfo", rebinding_getaddrinfo)
    monkeypatch.setattr(provider_definitions, "PROBE_TIMEOUT_SEC", 2.0)

    with pytest.raises(HTTPException) as caught:
        await provider_definitions._probe_openai_compat(
            default_base_url="http://rebind.example/v1",
            api_key="sk-test-key",
            probe_model_id="probe-model",
        )

    assert "does not allow connections" in caught.value.detail
