"""What checking replies against a caller's ``response_format`` schema costs, through the real routes.

Every non-streaming reply that asks for JSON is checked against the request's
schema on the event loop (``serving.protocols.structured_output``), whichever
route took it: the chat and legacy completion routes and ``/v1/responses`` all
serve it through the chat execution, as batch items do. The checks of one
request share a few milliseconds, and nothing of one request's checks carries
over to another's. A schema the check cannot use, however deeply it nests,
holds the reply only to being JSON and never fails the request, and a reply
nested past the check's limit is held only to being JSON too. The gateway
runs in process with its real routes; only the upstream is a stand-in,
answering what each test gives it.
"""

from __future__ import annotations

import gc
import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.protocols import structured_output
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import compat, completions, responses
from tests.fixtures.structured_output import (
    AMPLIFIED_REPLIES,
    DEEP_REPLIES,
    DESCRIBED_TWICE,
    MOST_CHECK_SECONDS,
    ORG_CHART_SCHEMA,
    chain_of,
    chain_under_items,
    exponential_schema,
    lift_limits,
    nested_too_deep,
    org_chart,
    production_limits,
    time_checks,
    unchecked_reasons,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from httpx import Response

pytestmark = pytest.mark.asyncio

MODEL = "structured-model"


class _Upstream(BaseAdapter):
    """Answers each call with the next of the replies it was given, the last one again after."""

    def __init__(self) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="openai",
                base_url="https://upstream.test",
                context_length=8192,
                max_output_length=4096,
            )
        )
        self.answer("{}")

    def answer(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls = 0

    async def chat_completion(self, messages: list[dict[str, Any]], **params: Any) -> dict:
        self.calls += 1
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return self.format_response(content=reply, model=MODEL)

    async def stream_chat_completion(self, messages, **params):  # pragma: no cover
        raise AssertionError("these requests do not stream")
        yield


def _app(monkeypatch, upstream: _Upstream) -> FastAPI:
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    router = FixedRouter()
    router.register_route(MODEL, [(upstream, 1.0)])
    runtime_settings = MagicMock()
    runtime_settings.get_bool = AsyncMock(return_value=False)
    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router, log_store=None, runtime_settings=runtime_settings
    )
    install_error_handlers(app)
    for routes in (completions.router, compat.router, responses.router):
        app.include_router(routes)
    return app


def _json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}


def _chat(schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": MODEL,
        "messages": [{"role": "user", "content": "Hi"}],
        "response_format": _json_schema(schema),
    }


def _responses(schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": MODEL,
        "input": "Hi",
        "text": {"format": {"type": "json_schema", "name": "x", "schema": schema}},
    }


ROUTES: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {
    "chat-completions": ("/v1/chat/completions", _chat),
    "completion": ("/completion", _chat),
    "responses": ("/v1/responses", _responses),
}


async def _ask(app: FastAPI, route: str, schema: dict[str, Any]) -> str:
    """Send one request through *route* and return the text of its reply."""
    path, body = ROUTES[route]
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://gateway.test") as client:
        response = await client.post(path, json=body(schema))
    assert response.status_code == 200, response.text
    answer = response.json()
    if "choices" in answer:
        return answer["choices"][0]["message"]["content"]
    return next(
        part["text"]
        for item in answer["output"]
        if item["type"] == "message"
        for part in item["content"]
    )


async def test_a_long_reply_to_a_schema_costly_for_each_item_takes_a_few_milliseconds(monkeypatch):
    production_limits(monkeypatch)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    taken = time_checks(monkeypatch)
    # 2**12 steps for each of 239 integers: a short schema within its limits.
    upstream.answer(json.dumps(list(range(239))))
    gc.collect()

    await _ask(app, "chat-completions", chain_under_items(12))

    assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize("route", ROUTES)
async def test_every_route_enforces_the_schema_check_budget(monkeypatch, route):
    """All routes share the same structured-output check and enforce its budget."""
    production_limits(monkeypatch)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    taken = time_checks(monkeypatch)
    upstream.answer("{}")
    gc.collect()

    assert await _ask(app, route, exponential_schema()) == "{}"
    assert upstream.calls == 1
    assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize("keyword", ["anyOf", "not"])
async def test_a_long_reply_described_at_each_level_on_the_way_back_takes_a_few_milliseconds(
    monkeypatch, keyword
):
    production_limits(monkeypatch)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    taken = time_checks(monkeypatch)
    # The reply misses the last of 60 levels, and each anyOf, or every other
    # not, describes it on the way back up, once its sub-checks are done,
    # where the time was not checked: 25-115 ms a request.
    reply = json.dumps(list(range(20_000)))
    upstream.answer(reply)
    gc.collect()

    assert await _ask(app, "chat-completions", chain_of(keyword)) == reply
    assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize(
    ("reply", "depth"),
    [
        pytest.param(*case, id=name)
        for replies in (DEEP_REPLIES, AMPLIFIED_REPLIES)
        for name, case in replies.items()
    ],
)
async def test_a_deeply_nested_reply_described_in_an_error_takes_a_few_milliseconds(
    monkeypatch, caplog, reply, depth
):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    # The limits stay lifted (tests/conftest.py): the reply's depth alone has to
    # stop the check, and on a loaded runner the processor limit can first.
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    taken = time_checks(monkeypatch)
    # The schema describes the reply twice in one step, where the time was not
    # checked, in time in proportion to its length times its depth: up to
    # some 290 ms a request.
    upstream.answer(reply)
    gc.collect()

    assert await _ask(app, "chat-completions", DESCRIBED_TWICE) == reply
    assert unchecked_reasons(caplog.records) == nested_too_deep(reply, depth)
    assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize("route", ROUTES)
async def test_an_ordinary_reply_nested_9_deep_in_chinese_is_asked_again_when_it_misses(
    monkeypatch, caplog, route
):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    # Some 21,000 characters, nested 9 deep.
    name = "\u7814\u53d1\u90e8"
    upstream.answer(org_chart(name, 6, miss=True), org_chart(name, 6))

    assert await _ask(app, route, ORG_CHART_SCHEMA) == org_chart(name, 6)
    assert upstream.calls == 2
    assert unchecked_reasons(caplog.records) == []


async def test_a_schema_is_still_applied_in_full_after_another_callers_costly_requests(
    monkeypatch,
):
    route = "chat-completions"
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    # 2**2 steps for each integer: an ordinary reply is checked in full, a
    # reply of 100,000 integers runs out of its request's time.
    schema = chain_under_items(2)

    async def ordinary_request() -> None:
        # The limits lifted: a loaded runner can keep the check waiting.
        lift_limits(monkeypatch)
        upstream.answer('[1, "two"]', "[1, 2]")
        assert await _ask(app, route, schema) == "[1, 2]"
        assert upstream.calls == 2

    await ordinary_request()
    production_limits(monkeypatch)
    taken = time_checks(monkeypatch)
    for costly_schema, reply in [
        (schema, json.dumps(list(range(100_000)))),
        (exponential_schema(), "{}"),
    ]:
        upstream.answer(reply)
        taken.clear()
        gc.collect()

        assert await _ask(app, route, costly_schema) == reply
        assert upstream.calls == 1
        assert sum(taken) < MOST_CHECK_SECONDS
    await ordinary_request()


async def test_a_schema_nested_as_deep_as_the_body_parser_takes_never_fails_the_request(
    monkeypatch,
):
    # The check of a schema nested just short of the parser's limit raised
    # after the upstream had answered: a 500, and that reply went unbilled.
    # Each schema is decoded afresh, not found among the checks built before.
    structured_output._validator.cache_clear()
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    body = json.dumps(_chat({"type": "integer", "$comment": "NESTED"}))
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://gateway.test") as client:

        async def send(levels: int) -> Response:
            upstream.answer('"x"')
            return await client.post(
                "/v1/chat/completions",
                content=body.replace('"NESTED"', "[" * levels + "]" * levels),
                headers={"content-type": "application/json"},
            )

        # The fewest levels the parser refuses, wherever this interpreter puts it.
        parsed, refused = 1, 1_024
        while (await send(refused)).status_code != 400:
            assert refused < 1 << 20, "the body parser took any nesting"
            parsed, refused = refused, 2 * refused
        while refused - parsed > 1:
            middle = (parsed + refused) // 2
            if (await send(middle)).status_code == 400:
                refused = middle
            else:
                parsed = middle

        # The full depth sweep lives in test_structured_output.py; here verify
        # the HTTP route boundary right below the parser's refusal depth.
        for levels in sorted({max(1, refused - 4), max(1, refused - 1)}):
            response = await send(levels)

            assert response.status_code == 200, levels
            assert response.json()["choices"][0]["message"]["content"] == '"x"'
            assert upstream.calls == 1


@pytest.mark.parametrize("route", ROUTES)
async def test_a_reply_unwrapped_around_a_lone_surrogate_is_returned_not_a_500(monkeypatch, route):
    # Unwrapped from its fence with every character as it is, the JSON held
    # the lone surrogate the reply had escaped, which no response can encode:
    # a 500 once the upstream had answered.
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    upstream.answer('```json\n"\\ud800"\n```')

    assert json.loads(await _ask(app, route, {"type": "string"})) == "\ud800"
    assert upstream.calls == 1


_MESSAGES_SCHEMA = {
    "type": "object",
    "required": ["answer"],
    "properties": {"answer": {"type": "integer"}},
}


def _messages(**extra):
    return {
        "model": "glm-4.7",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "Hi"}],
        "output_config": {"format": {"type": "json_schema", "schema": _MESSAGES_SCHEMA}},
        **extra,
    }


async def _post_messages(client, **extra):
    from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

    return await client.post(
        "/v1/messages", headers={"x-api-key": ANTHROPIC_TEST_API_KEY}, json=_messages(**extra)
    )


async def test_messages_top_level_response_format_does_not_enable_paid_retries(
    monkeypatch, anthropic_test_client, anthropic_compat_router
):
    adapter = anthropic_compat_router.routes["glm-4.7"].adapters[0][0]
    adapter.config.supports_structured_output = True
    send = AsyncMock(
        return_value={
            "choices": [
                {"message": {"role": "assistant", "content": "plain"}, "finish_reason": "stop"}
            ]
        }
    )
    monkeypatch.setattr(adapter, "_post_with_pool", send)
    response = await _post_messages(
        anthropic_test_client, output_config={}, response_format={"type": "json_object"}
    )
    assert response.status_code == 200, response.text
    send.assert_awaited_once()
    assert send.await_args.args[1]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("forwards", [True, False])
@pytest.mark.parametrize("stream", [True, False])
async def test_messages_schema_reaches_the_wire_or_prompt(
    monkeypatch, anthropic_test_client, anthropic_compat_router, forwards, stream
):
    from serving.adapters.upstream_limiter import UpstreamSlot

    adapter = anthropic_compat_router.routes["glm-4.7"].adapters[0][0]
    adapter.config.supports_structured_output = forwards
    sent = []
    answer = '{"answer":42}'

    async def post(url, payload, **kwargs):
        sent.append(payload)
        return {
            "choices": [
                {
                    "message": {"role": "assistant", "content": f"```json\n{answer}\n```"},
                    "finish_reason": "stop",
                }
            ]
        }

    async def chunks():
        yield 'data: {"choices":[{"delta":{"content":"plain text"},"finish_reason":"stop"}]}\n\n'
        yield "data: [DONE]\n\n"

    async def open_stream(url, payload, **kwargs):
        sent.append(payload)
        it = chunks()
        yield it, None, await anext(it), UpstreamSlot(None)

    monkeypatch.setattr(adapter, "_post_with_pool", post)
    monkeypatch.setattr(adapter, "_open_stream_with_pool", open_stream)
    response = await _post_messages(anthropic_test_client, stream=stream)
    assert response.status_code == 200, response.text
    [payload] = sent
    assert "output_config" not in payload
    prompt = payload["messages"][-1]["content"]
    if forwards:
        assert payload["response_format"]["type"] == "json_schema"
        assert payload["response_format"]["json_schema"]["schema"] == _MESSAGES_SCHEMA
        assert prompt == "Hi"
    else:
        assert "response_format" not in payload
        assert json.loads(prompt.splitlines()[-1]) == _MESSAGES_SCHEMA
    # Neither mocked provider reports usage. Estimate the schema once in
    # whichever form was actually sent.
    from serving.adapters.base import estimate_request_prompt_tokens

    expected = estimate_request_prompt_tokens(payload["messages"])
    if forwards:
        from serving.utils.tokens import estimate_prompt_tokens_bounded

        expected = estimate_prompt_tokens_bounded(
            payload["messages"],
            extra_texts=(json.dumps(payload["response_format"], ensure_ascii=False),),
        )
    if stream:
        events = [json.loads(s[6:]) for s in response.text.splitlines() if s.startswith("data: ")]
        final = next(e["usage"] for e in events if e["type"] == "message_delta")
        assert final["input_tokens"] == expected
        assert "plain text" in response.text
        assert "message_stop" in response.text
    else:
        assert response.json()["usage"]["input_tokens"] == expected
        assert json.loads(response.json()["content"][0]["text"]) == json.loads(answer)


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("forwards", [True, False])
async def test_messages_charges_every_generated_reply_but_returns_only_the_last_usage(
    monkeypatch, anthropic_test_client, anthropic_compat_router, success, forwards
):
    from serving.servers.routers import anthropic_messages

    adapter = anthropic_compat_router.routes["glm-4.7"].adapters[0][0]
    adapter.config.supports_structured_output = forwards
    calls = []

    async def post(url, payload, **kwargs):
        calls.append(payload)
        answer = '{"answer":42}' if success and len(calls) == 2 else '{"wrong":0}'
        return {
            "choices": [
                {"message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
        }

    monkeypatch.setattr(adapter, "_post_with_pool", post)
    charge = MagicMock(return_value=None)
    monkeypatch.setattr(anthropic_messages.spend_ledger, "charge", charge)
    response = await _post_messages(anthropic_test_client)
    assert response.status_code == 200, response.text
    count = 2 if success else 1 + structured_output.MAX_STRUCTURED_RETRIES
    assert len(calls) == count
    assert calls[1]["messages"][-1]["content"].count("JSON Schema") == 1
    assert response.json()["content"][0]["text"] == ('{"answer":42}' if success else '{"wrong":0}')
    assert response.json()["usage"]["output_tokens"] == 3
    charge.assert_called_once()
    billed = charge.call_args.args[2]
    assert billed["prompt_tokens"] == count * 10
    assert billed["completion_tokens"] == count * 3
    assert billed["total_tokens"] == count * 13


@pytest.mark.parametrize(
    "fmt",
    [
        None,
        "json",
        {"type": "text"},
        {"type": "json_schema"},
        {"type": "json_schema", "schema": {"type": "invalid"}},
    ],
)
async def test_messages_unusable_schema_is_a_400_before_streaming(
    monkeypatch, anthropic_test_client, anthropic_compat_router, fmt
):
    adapter = anthropic_compat_router.routes["glm-4.7"].adapters[0][0]
    send = MagicMock()
    monkeypatch.setattr(adapter, "stream_messages", send)
    response = await _post_messages(
        anthropic_test_client, stream=True, output_config={"format": fmt}
    )
    assert response.status_code == 400, response.text
    assert "output_config.format" in response.json()["error"]["message"]
    send.assert_not_called()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "schema",
    [
        {"$ref": "#/$defs/missing"},
        {"properties": {"optional": {"$ref": "#/$defs/missing"}}},
        {"allOf": [True], "$ref": "#/allOf/1"},
        {"type": "object", "$ref": "#/type"},
        {"$ref": "#/custom", "custom": {"$ref": "#/$defs/missing"}},
        {"$ref": "#/custom", "custom": {"properties": None}},
        {"$ref": "#/custom", "custom": {"type": "invalid"}},
        {"$ref": "#/custom", "custom": {"properties": {"value": {"required": "name"}}}},
        {"$ref": "#/custom", "custom": {"$ref": "#/other"}, "other": {"minimum": "zero"}},
    ],
)
async def test_messages_invalid_ref_is_a_400_before_dispatch(
    monkeypatch, anthropic_test_client, anthropic_compat_router, stream, schema
):
    adapter = anthropic_compat_router.routes["glm-4.7"].adapters[0][0]
    send = MagicMock()
    monkeypatch.setattr(adapter, "stream_messages" if stream else "messages", send)
    response = await _post_messages(
        anthropic_test_client,
        stream=stream,
        output_config={"format": {"type": "json_schema", "schema": schema}},
    )
    assert response.status_code == 400, response.text
    assert "$ref" in response.json()["error"]["message"]
    send.assert_not_called()


async def test_messages_accepts_recursive_custom_schema_and_ignores_unreferenced_data():
    schema = {
        "$ref": "#/custom",
        "custom": {"type": "object", "properties": {"next": {"$ref": "#/custom"}}},
        "metadata": {"type": "invalid"},
    }
    assert await structured_output.schema_refusal(schema) is None


async def test_messages_accepts_recursive_refs_and_ignores_literal_refs():
    schema = {
        "$ref": "#/$defs/a~1b",
        "$defs": {
            "a/b": {"properties": {"next": {"$ref": "#"}, "end": {"$ref": "#/$defs/ok"}}},
            "ok": True,
        },
        "examples": [{"$ref": "#/$defs/missing"}],
    }
    assert await structured_output.schema_refusal(schema) is None


@pytest.mark.parametrize("schema", [_MESSAGES_SCHEMA, {"$ref": "#/$defs/missing"}])
async def test_messages_native_schema_passes_through_without_reasking(
    monkeypatch, anthropic_test_client, schema
):
    from tests.fixtures.anthropic_upstream import record_upstream

    upstream = record_upstream(monkeypatch)
    config = {"format": {"type": "json_schema", "schema": schema}}
    response = await _post_messages(
        anthropic_test_client, model="claude-opus-4.7", output_config=config
    )
    assert response.status_code == 200, response.text
    [sent] = upstream
    assert sent["json"]["output_config"] == config
    assert "response_format" not in sent["json"]


@pytest.mark.parametrize(
    ("limit", "forwards", "expected", "lower_limit"),
    [
        (4000, True, 1, False),
        (8000, True, 2, False),
        (4000, False, 2, False),
        pytest.param(8000, True, 2, True, id="limit-drops-before-second-retry"),
    ],
)
async def test_messages_rechecks_offload_limit_for_the_enlarged_retry(
    monkeypatch,
    anthropic_test_client,
    anthropic_compat_router,
    limit,
    forwards,
    expected,
    lower_limit,
):
    from routing.backends import LeafBackend
    from routing.endpoints import route_id_for_adapter
    from routing.offload import OffloadPolicy
    from serving.servers.routers import anthropic_messages

    router = anthropic_compat_router
    adapter = router.routes["glm-4.7"].adapters[0][0]
    adapter.config.supports_structured_output = forwards
    router.offload_policy_resolver = MagicMock()

    def set_limit(value):
        router.offload_policy_resolver.get_offload_policy.return_value = OffloadPolicy(
            route_id=route_id_for_adapter(adapter), wait_seconds=1, max_input_tokens=value
        )

    set_limit(limit)
    schema = {**_MESSAGES_SCHEMA, "description": "abc " * 3000}
    config = {"format": {"type": "json_schema", "schema": schema}}
    calls = []
    via_leaf = []
    original = LeafBackend.chat_completion

    async def track(leaf, messages, **params):
        via_leaf.append(messages)
        return await original(leaf, messages, **params)

    async def post(url, payload, **kwargs):
        calls.append(payload)
        if lower_limit and len(calls) == 2:
            set_limit(4000)
        content = "wrong" if len(calls) == 1 or lower_limit else '{"answer":42}'
        return {
            "choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
        }

    monkeypatch.setattr(LeafBackend, "chat_completion", track)
    monkeypatch.setattr(adapter, "_post_with_pool", post)
    charge = MagicMock(return_value=None)
    monkeypatch.setattr(anthropic_messages.spend_ledger, "charge", charge)
    response = await _post_messages(anthropic_test_client, output_config=config)
    assert response.status_code == 200, response.text
    assert len(calls) == expected
    assert len(via_leaf) == expected
    assert response.json()["content"][0]["text"] == (
        "wrong" if expected == 1 or lower_limit else '{"answer":42}'
    )
    charge.assert_called_once()
    assert charge.call_args.args[2]["prompt_tokens"] == 10 * expected


@pytest.mark.parametrize("forwards", [False, True])
@pytest.mark.parametrize("sent", [False, True])
async def test_cancelled_messages_retry_bills_completed_generation_and_only_sent_prompt(
    monkeypatch, anthropic_test_client, anthropic_compat_router, sent, forwards
):
    import asyncio

    from serving.adapters.dispatch_watch import report_sent
    from serving.servers.routers import anthropic_messages

    adapter = anthropic_compat_router.routes["glm-4.7"].adapters[0][0]
    adapter.config.supports_structured_output = forwards
    calls = []

    async def post(url, payload, **kwargs):
        calls.append(payload)
        if len(calls) == 1:
            report_sent()
            return {
                "choices": [
                    {"message": {"role": "assistant", "content": "plain"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
            }
        if sent:
            report_sent()
        raise asyncio.CancelledError

    monkeypatch.setattr(adapter, "_post_with_pool", post)
    charge = MagicMock(return_value=None)
    monkeypatch.setattr(anthropic_messages.spend_ledger, "charge", charge)
    with pytest.raises(asyncio.CancelledError):
        await _post_messages(anthropic_test_client)
    assert len(calls) == 2
    charge.assert_called_once()
    billed = charge.call_args.args[2]
    assert billed["completion_tokens"] == 3
    if sent:
        retry = calls[1]
        assert ("response_format" in retry) is forwards
        assert "JSON Schema" in retry["messages"][-1]["content"]
        expected = anthropic_messages._estimate_request_input_tokens(
            {
                "messages": retry["messages"],
                "output_config": _messages()["output_config"] if forwards else {},
            }
        )
        assert billed["prompt_tokens"] == 10 + expected
    else:
        assert billed["prompt_tokens"] == 10


@pytest.mark.parametrize("leased", [False, True])
async def test_routed_messages_reask_preserves_options_and_final_route(
    anthropic_compat_router, leased
):
    from serving.routing_runtime.checkout import _BoundLeaseScope
    from serving.servers.routers.anthropic_messages import _RoutedMessagesDispatcher
    from serving.utils import context as req_ctx

    def reply(text, provider):
        return {
            "choices": [
                {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9},
            "_routing": {"provider": provider},
        }

    original_lease = req_ctx.get_bundle_lease()
    lease = object() if leased else original_lease
    replies = iter([reply("wrong", "one"), reply('{"answer":42}', "two")])

    async def send(*args, **kwargs):
        assert req_ctx.get_bundle_lease() is lease
        assert kwargs["routing_options"].bundle_lease is lease
        return next(replies)

    router = MagicMock()
    router.chat_completion = AsyncMock(side_effect=send)
    dispatcher = _RoutedMessagesDispatcher(
        router=router,
        canonical="glm-4.7",
        representative_adapter=anthropic_compat_router.routes["glm-4.7"].adapters[0][0],
        modalities=frozenset(),
        endpoint_scope=frozenset({"one", "two"}),
        lease_scope=_BoundLeaseScope(lease) if leased else None,
    )
    sink = {}
    response = await dispatcher.messages(_messages(), request_id="test", usage_sink=sink)
    assert req_ctx.get_bundle_lease() is original_lease
    first, retry = router.chat_completion.await_args_list
    from routing.backends_leaf import LEAF_EXECUTOR_PARAM

    first_options = dict(first.kwargs)
    retry_options = dict(retry.kwargs)
    assert first_options.pop(LEAF_EXECUTOR_PARAM) is not retry_options.pop(LEAF_EXECUTOR_PARAM)
    assert first_options == retry_options
    assert retry.kwargs["routing_options"].endpoint_scope == {"one", "two"}
    assert retry.kwargs["response_format"]["json_schema"]["schema"] == _MESSAGES_SCHEMA
    assert response["content"][0]["text"] == '{"answer":42}'
    assert sink["_routing"]["provider"] == "two"
    assert sink["openai_usage"]["total_tokens"] == 9
    assert sink["billing_usage"]["total_tokens"] == 18
