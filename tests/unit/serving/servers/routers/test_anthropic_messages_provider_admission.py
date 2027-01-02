"""Regression tests: /v1/messages honors circuit health and provider disable.

This surface forwards an Anthropic-native body, which FixedRouter has no method
for, so it picks its own adapter instead of dispatching through the router. Both
of the router's admission rules therefore have to be applied at the pick site:
an open circuit must be skipped while a healthy sibling exists, and an
admin-disabled provider must not serve traffic here.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from routing.endpoints import endpoint_id_for_adapter
from routing.offload import OffloadPolicy
from serving.adapters import OpenAICompatAdapter
from serving.adapters.base import ModelConfig
from serving.servers.routers import anthropic_messages
from serving.surfaces.messages import preparation as messages_preparation

DUAL_MODEL = "dual-provider-model"
SINGLE_MODEL = "glm-4.7"
PRIMARY_URL = "https://example-primary.test"
BACKUP_URL = "https://example-backup.test"
THIRD_URL = "https://example-third.test"

_PRICING = {
    "prompt": "0.6",
    "completion": "2.2",
    "image": "0",
    "request": "0",
    "input_cache_reads": "0",
    "input_cache_writes": "0",
}


@pytest.mark.asyncio
async def test_missing_source_quote_refuses_before_anthropic_dispatch(
    anthropic_test_client, anthropic_app_services, monkeypatch
):
    from serving.utils import context as req_ctx

    adapter = anthropic_app_services.router.routes[SINGLE_MODEL].adapters[0][0]
    adapter.config.pricing_source = {"provider": "deepseek", "model": "deepseek-flash"}
    dispatch = AsyncMock()
    monkeypatch.setattr(adapter, "messages", dispatch)
    monkeypatch.setattr(adapter, "stream_messages", dispatch)
    with req_ctx.push(pricing_snapshot=None):
        response = await anthropic_test_client.post(
            "/v1/messages",
            headers=_auth(),
            json={
                "model": SINGLE_MODEL,
                "max_tokens": 16,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    assert response.status_code == 503
    dispatch.assert_not_called()


def _auth():
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    return {"x-api-key": ANTHROPIC_TEST_API_KEY}


def _adapter(provider: str, base_url: str) -> OpenAICompatAdapter:
    return OpenAICompatAdapter(
        ModelConfig(
            id=DUAL_MODEL,
            name=DUAL_MODEL,
            provider=provider,
            base_url=base_url,
            api_key=f"{provider}-test",
            chat_path="/chat/completions",
            max_output_length=1024,
            supported_params=["temperature", "max_tokens", "stream"],
            pricing=_PRICING,
        )
    )


def _tiered_adapter(provider: str, base_url: str, keys_min_roles: dict[str, str]):
    """Build an adapter whose key pool reserves each key for a minimum role."""
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=DUAL_MODEL,
            name=DUAL_MODEL,
            provider=provider,
            base_url=base_url,
            api_keys=list(keys_min_roles),
            chat_path="/chat/completions",
            max_output_length=1024,
            pricing=_PRICING,
        )
    )
    for key, role in keys_min_roles.items():
        adapter._key_pool.set_key_min_role(key, role)
    return adapter


def _register_dual_route(router):
    """Register one model served by a preferred provider and a backup."""
    primary = _adapter("zai", PRIMARY_URL)
    backup = _adapter("ollama", BACKUP_URL)
    router.register_route(DUAL_MODEL, [(primary, 0.9), (backup, 0.1)])
    return primary, backup


def _open_circuit(router, adapter) -> None:
    """Drive an adapter's circuit to OPEN through the real failure path."""
    registry = router.endpoint_health_registry
    endpoint_id = endpoint_id_for_adapter(adapter)
    for _ in range(20):
        registry.record_failure(endpoint_id, reason="test_outage")
        if not registry.allow_request(endpoint_id):
            return
    raise AssertionError(f"circuit for {endpoint_id} never opened")


class _StaticDisabledResolver:
    """Minimal admin disabled-provider resolver."""

    def __init__(self, disabled: set[str]) -> None:
        self._disabled = set(disabled)

    def is_disabled(self, provider: str) -> bool:
        return provider in self._disabled


def _capture_upstream(monkeypatch) -> list[str]:
    """Patch the HTTP client and return the list of URLs it is asked to POST."""
    from serving.http import AsyncHTTPClient

    urls: list[str] = []
    upstream_resp = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": DUAL_MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        urls.append(url)
        if url.endswith("/messages"):
            return {
                "id": "msg_native",
                "type": "message",
                "role": "assistant",
                "model": "claude-test",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 1},
            }
        return upstream_resp

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)
    return urls


def _body(model: str = DUAL_MODEL) -> dict:
    return {
        "model": model,
        "max_tokens": 50,
        "messages": [{"role": "user", "content": "hi"}],
    }


class _OffloadPolicies:
    """Minimal offload policy source for the dual-provider model."""

    def __init__(self, policy: OffloadPolicy) -> None:
        self.policy = policy

    def get_offload_policy(self, model_id: str) -> OffloadPolicy | None:
        return self.policy if model_id == DUAL_MODEL else None


def _native_adapter(provider: str, base_url: str):
    """Build a native Anthropic adapter, which is forwarded the Anthropic body as it is."""
    from serving.adapters import AnthropicAdapter

    return AnthropicAdapter(
        ModelConfig(
            id=DUAL_MODEL,
            name=DUAL_MODEL,
            provider=provider,
            base_url=base_url,
            api_key=f"{provider}-test",
            provider_model_id="claude-test",
            max_output_length=1024,
            pricing=_PRICING,
        )
    )


def _schema_body() -> dict:
    """A short prompt with a structured-output schema of about 115 estimated tokens."""
    body = _body()
    body["output_config"] = {
        "format": {"type": "json_schema", "schema": {"type": "object", "description": "x" * 400}}
    }
    return body


def _offload_to_backup(router, *, max_input_tokens: int):
    """Make the backup the model's offload route, and the only route admitted."""
    primary, backup = _register_dual_route(router)
    router.offload_policy_resolver = _OffloadPolicies(
        OffloadPolicy(
            route_id=endpoint_id_for_adapter(backup),
            wait_seconds=1.0,
            max_input_tokens=max_input_tokens,
        )
    )
    _open_circuit(router, primary)
    return backup


@pytest.mark.asyncio
async def test_open_circuit_is_not_selected_while_a_healthy_adapter_exists(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """The preferred adapter's circuit is open: dispatch must go to the backup."""
    primary, _backup = _register_dual_route(anthropic_compat_router)
    _open_circuit(anthropic_compat_router, primary)
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == 200
    assert urls and urls[0].startswith(BACKUP_URL)


@pytest.mark.asyncio
async def test_admin_disabled_provider_does_not_serve_v1_messages(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """An admin-disabled provider is skipped in favor of an enabled sibling."""
    _primary, _backup = _register_dual_route(anthropic_compat_router)
    anthropic_compat_router.disabled_provider_resolver = _StaticDisabledResolver({"zai"})
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == 200
    assert urls and urls[0].startswith(BACKUP_URL)


@pytest.mark.asyncio
async def test_key_tier_preference_never_resurrects_an_inadmissible_adapter(
    anthropic_test_client, anthropic_compat_router
):
    """Admission runs first: the key-tier preference only reorders survivors.

    An adapter with an open circuit holds a key this caller could spend, and the
    next adapter's keys are reserved above them. Neither may win over the third,
    which is both admitted and serviceable.
    """
    open_circuit = _tiered_adapter("zai", PRIMARY_URL, {"free-key": "free"})
    reserved = _tiered_adapter("ollama", BACKUP_URL, {"pro-only-key": "pro"})
    serviceable = _tiered_adapter("featherless", THIRD_URL, {"shared-key": "free"})
    anthropic_compat_router.register_route(
        DUAL_MODEL, [(open_circuit, 0.8), (reserved, 0.1), (serviceable, 0.1)]
    )
    _open_circuit(anthropic_compat_router, open_circuit)

    _canonical, _route, adapter = await anthropic_messages._resolve(
        DUAL_MODEL, anthropic_compat_router, {"role": "free"}
    )

    assert adapter is serviceable


@pytest.mark.asyncio
@pytest.mark.parametrize("long_field", ["messages", "system"])
async def test_a_prompt_over_the_max_input_is_never_sent_to_the_offload_route(
    anthropic_test_client, anthropic_compat_router, monkeypatch, long_field
):
    """Over the max input the offload route is not a candidate, so nothing is left.

    The system prompt is part of the prompt the offload route would be sent, so it
    counts toward the size like the messages do.
    """
    _offload_to_backup(anthropic_compat_router, max_input_tokens=50)
    urls = _capture_upstream(monkeypatch)
    body = _body()
    if long_field == "messages":
        body["messages"] = [{"role": "user", "content": "x" * 400}]
    else:
        body["system"] = "x" * 400

    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 503
    assert r.json()["error"]["type"] == "overloaded_error"
    assert urls == []


@pytest.mark.asyncio
async def test_a_native_offload_route_counts_the_structured_output_schema(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """It would be forwarded ``output_config.format`` with the body, so the schema counts."""
    primary = _adapter("zai", PRIMARY_URL)
    offload = _native_adapter("anthropic", BACKUP_URL)
    anthropic_compat_router.register_route(DUAL_MODEL, [(primary, 0.9), (offload, 0.1)])
    anthropic_compat_router.offload_policy_resolver = _OffloadPolicies(
        OffloadPolicy(
            route_id=endpoint_id_for_adapter(offload), wait_seconds=1.0, max_input_tokens=50
        )
    )
    _open_circuit(anthropic_compat_router, primary)
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_schema_body(), headers=_auth())

    assert r.status_code == 503
    assert urls == []


@pytest.mark.asyncio
async def test_an_openai_backed_offload_route_counts_the_structured_output_schema(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    _offload_to_backup(anthropic_compat_router, max_input_tokens=50)
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_schema_body(), headers=_auth())

    assert r.status_code == 503
    assert urls == []


@pytest.mark.asyncio
async def test_count_tokens_still_answers_during_a_full_outage(
    anthropic_test_client, anthropic_compat_router
):
    """count_tokens is computed locally, so an outage must not blind the client."""
    adapter, _weight = anthropic_compat_router.routes[SINGLE_MODEL].adapters[0]
    _open_circuit(anthropic_compat_router, adapter)

    r = await anthropic_test_client.post(
        "/v1/messages/count_tokens",
        json={"model": SINGLE_MODEL, "messages": [{"role": "user", "content": "hi"}]},
        headers=_auth(),
    )

    assert r.status_code == 200
    assert r.json()["input_tokens"] > 0


def _image_body(*, with_pdf: bool = False, from_file: bool = False) -> dict:
    source = {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
    if from_file:
        source = {"type": "file", "file_id": "file_abc"}
    content = [{"type": "image", "source": source}]
    if with_pdf:
        pdf = {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="}
        content.append({"type": "document", "source": pdf})
    return {**_body(), "messages": [{"role": "user", "content": content}]}


@pytest.mark.asyncio
async def test_an_image_goes_to_the_route_that_accepts_it(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """The preferred route is text-only, and its adapter would drop the image."""
    _primary, backup = _register_dual_route(anthropic_compat_router)
    backup.config.input_modalities = ["text", "image"]
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_image_body(), headers=_auth())

    assert r.status_code == 200, r.text
    assert urls and urls[0].startswith(BACKUP_URL)


@pytest.mark.asyncio
async def test_a_native_route_that_declares_no_image_still_takes_one(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """It forwards the image, so only a translated route would lose it."""
    anthropic_compat_router.register_route(
        DUAL_MODEL,
        [(_adapter("zai", PRIMARY_URL), 0.9), (_native_adapter("other", BACKUP_URL), 0.1)],
    )
    urls = _capture_upstream(monkeypatch)

    await anthropic_test_client.post("/v1/messages", json=_image_body(), headers=_auth())

    assert urls and urls[0].startswith(BACKUP_URL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("min_role", "media", "expected_url"),
    [
        pytest.param("free", {}, BACKUP_URL, id="declared-image-route"),
        pytest.param("admin", {}, PRIMARY_URL, id="reserved-image-route"),
        pytest.param("free", {"with_pdf": True}, PRIMARY_URL, id="image-and-pdf"),
        pytest.param("free", {"from_file": True}, PRIMARY_URL, id="image-from-a-file"),
    ],
)
async def test_a_declared_image_route_must_be_able_to_serve_the_request(
    anthropic_test_client, anthropic_compat_router, monkeypatch, min_role, media, expected_url
):
    """The native route can forward the whole body even though it declares no image."""
    from serving.utils import context as req_ctx

    native = _native_adapter("anthropic", PRIMARY_URL)
    translated = _tiered_adapter("zai", BACKUP_URL, {"image-key": min_role})
    translated.config.input_modalities = ["text", "image"]
    anthropic_compat_router.register_route(DUAL_MODEL, [(native, 0.9), (translated, 0.1)])
    urls = _capture_upstream(monkeypatch)
    body = _image_body(**media)

    # Publish the test app's caller role to the key pool as real authentication does.
    with req_ctx.push(**{req_ctx.USER_ROLE: "internal"}):
        r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 200, r.text
    assert len(urls) == 1 and urls[0].startswith(expected_url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "media", [{"with_pdf": True}, {"from_file": True}], ids=["pdf", "image-from-a-file"]
)
@pytest.mark.parametrize("native_state", ["open", "disabled", "absent"])
async def test_an_image_route_cannot_stand_in_for_a_native_route(
    anthropic_test_client, anthropic_compat_router, monkeypatch, native_state, media
):
    translated = _adapter("zai", PRIMARY_URL)
    translated.config.input_modalities = ["text", "image"]
    native = _native_adapter("other", BACKUP_URL)
    routes = [(translated, 1.0)]
    if native_state != "absent":
        routes.append((native, 1.0))
    anthropic_compat_router.register_route(DUAL_MODEL, routes)
    if native_state == "open":
        _open_circuit(anthropic_compat_router, native)
    elif native_state == "disabled":
        anthropic_compat_router.disabled_provider_resolver = _StaticDisabledResolver({"other"})
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_image_body(**media), headers=_auth())

    if native_state == "open":
        assert r.status_code == 503, r.text
        error_type = "overloaded_error"
        message = f"No provider is currently available for model '{DUAL_MODEL}'"
    else:
        assert r.status_code == 400, r.text
        error_type = "invalid_request_error"
        message = (
            f"Model '{DUAL_MODEL}' cannot read a document from a PDF, URL or file source, or an "
            "image from a file source: send the document's text, or the image as base64 or a URL"
        )
    assert r.json() == {"type": "error", "error": {"type": error_type, "message": message}}
    assert urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("with_pdf", [False, True], ids=["image-only", "image-and-pdf"])
async def test_a_small_call_reroutes_only_if_the_target_can_read_the_whole_request(
    anthropic_test_client, anthropic_compat_router, monkeypatch, with_pdf
):
    reasoner = _native_adapter("anthropic", PRIMARY_URL)
    reasoner.config.supported_params = ["max_tokens", "thinking"]
    anthropic_compat_router.register_route(DUAL_MODEL, [(reasoner, 1.0)])
    target = anthropic_compat_router.routes[SINGLE_MODEL].adapters[0][0]
    target.config.input_modalities = ["text", "image"]
    monkeypatch.setattr(messages_preparation, "_SMALL_MAXTOK_REROUTE_TARGET", SINGLE_MODEL)
    monkeypatch.setattr(messages_preparation, "_reroute_enabled", AsyncMock(return_value=True))
    urls = _capture_upstream(monkeypatch)

    body = _image_body(with_pdf=with_pdf)
    r = await anthropic_test_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 200, r.text
    expected_url = PRIMARY_URL if with_pdf else target.config.base_url
    assert len(urls) == 1 and urls[0].startswith(expected_url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_route", "status", "error_type", "message"),
    [
        # None of the model's routes takes images, whatever their state.
        ("none", 400, "invalid_request_error", "does not support image input"),
        # One does, but only an administrator can bring it back.
        ("disabled", 400, "invalid_request_error", "no enabled route that accepts image input"),
        # One does, and may recover by itself.
        ("open", 503, "overloaded_error", "No provider is currently available"),
    ],
)
async def test_an_image_no_route_can_take_is_refused_before_dispatch(
    anthropic_test_client,
    anthropic_compat_router,
    monkeypatch,
    image_route,
    status,
    error_type,
    message,
):
    _primary, backup = _register_dual_route(anthropic_compat_router)
    if image_route != "none":
        backup.config.input_modalities = ["text", "image"]
    if image_route == "disabled":
        anthropic_compat_router.disabled_provider_resolver = _StaticDisabledResolver({"ollama"})
    if image_route == "open":
        _open_circuit(anthropic_compat_router, backup)
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_image_body(), headers=_auth())

    assert r.status_code == status, r.text
    assert r.json()["error"]["type"] == error_type
    assert message in r.json()["error"]["message"]
    assert urls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled_by", ["provider", "weight"])
async def test_a_disabled_native_route_does_not_make_an_image_retryable(
    anthropic_test_client, anthropic_compat_router, monkeypatch, disabled_by
):
    native = _native_adapter("other", BACKUP_URL)
    weight = 0.0 if disabled_by == "weight" else 0.1
    anthropic_compat_router.register_route(
        DUAL_MODEL, [(_adapter("zai", PRIMARY_URL), 0.9), (native, weight)]
    )
    if disabled_by == "provider":
        anthropic_compat_router.disabled_provider_resolver = _StaticDisabledResolver({"other"})
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_image_body(), headers=_auth())

    assert r.status_code == 400, r.text
    assert "no enabled route that accepts image input" in r.json()["error"]["message"]
    assert urls == []


@pytest.mark.asyncio
async def test_an_undeclared_native_route_with_an_open_circuit_is_worth_a_retry(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """It took images before the outage and will again: not a 400."""
    native = _native_adapter("other", BACKUP_URL)
    anthropic_compat_router.register_route(
        DUAL_MODEL, [(_adapter("zai", PRIMARY_URL), 0.9), (native, 0.1)]
    )
    _open_circuit(anthropic_compat_router, native)
    urls = _capture_upstream(monkeypatch)

    r = await anthropic_test_client.post("/v1/messages", json=_image_body(), headers=_auth())

    assert r.status_code == 503, r.text
    assert urls == []


@pytest.mark.asyncio
async def test_a_batch_item_waits_for_a_muted_image_route(anthropic_compat_router):
    """A route of the batch range may come back, so the item is retried, not failed."""
    from fastapi import HTTPException

    _primary, backup = _register_dual_route(anthropic_compat_router)
    backup.config.input_modalities = ["text", "image"]
    anthropic_compat_router.disabled_provider_resolver = _StaticDisabledResolver({"ollama"})
    batch_scope = frozenset(
        endpoint_id_for_adapter(entry[0])
        for entry in anthropic_compat_router.routes[DUAL_MODEL].adapters
    )

    with pytest.MonkeyPatch.context() as patch, pytest.raises(HTTPException) as raised:
        patch.setattr(messages_preparation, "batch_endpoint_scope", lambda *_a, **_k: batch_scope)
        messages_preparation._pick_dispatch_adapter(
            DUAL_MODEL,
            DUAL_MODEL,
            anthropic_compat_router,
            "free",
            batch_routes_only=True,
            modalities=frozenset({"image"}),
        )

    assert raised.value.status_code == 503


@pytest.mark.asyncio
async def test_a_tool_argument_with_a_lone_surrogate_is_answered(
    anthropic_test_client, anthropic_compat_router, monkeypatch
):
    """UTF-8 cannot encode it, so the answer keeps it as the JSON escape it came as."""
    from serving.http import AsyncHTTPClient

    _register_dual_route(anthropic_compat_router)
    arguments = r'{"text": "cut \ud83d"}'
    call = {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": arguments}}

    async def fake_post(self, url, json=None, headers=None, timeout=None):
        return {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "model": DUAL_MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }

    monkeypatch.setattr(AsyncHTTPClient, "json_post", fake_post)

    r = await anthropic_test_client.post("/v1/messages", json=_body(), headers=_auth())

    assert r.status_code == 200
    assert r.json()["content"][-1]["input"] == {"text": "cut \ud83d"}
