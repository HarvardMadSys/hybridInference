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
        router=router, db_logger=None, log_store=None, runtime_settings=runtime_settings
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


def _legacy(schema: dict[str, Any]) -> dict[str, Any]:
    return {"model": MODEL, "prompt": "Hi", "response_format": _json_schema(schema)}


def _responses(schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": MODEL,
        "input": "Hi",
        "text": {"format": {"type": "json_schema", "name": "x", "schema": schema}},
    }


ROUTES: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]] = {
    "chat-completions": ("/v1/chat/completions", _chat),
    "completion": ("/completion", _chat),
    "completions": ("/v1/completions", _legacy),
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


@pytest.mark.parametrize("route", ROUTES)
async def test_the_reported_schema_takes_a_request_a_few_milliseconds(monkeypatch, route):
    production_limits(monkeypatch)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    taken = time_checks(monkeypatch)
    for round_ in range(3):
        # 2**30 steps for "{}"; "5" misses at once, so it is asked again.
        upstream.answer("5", "5", "{}")
        taken.clear()
        gc.collect()

        await _ask(app, route, exponential_schema(title=f"round {round_}"))

        assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize("route", ROUTES)
async def test_a_long_reply_to_a_schema_costly_for_each_item_takes_a_few_milliseconds(
    monkeypatch, route
):
    production_limits(monkeypatch)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    taken = time_checks(monkeypatch)
    # 2**12 steps for each of 239 integers: a short schema within its limits.
    upstream.answer(json.dumps(list(range(239))))
    gc.collect()

    await _ask(app, route, chain_under_items(12))

    assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("keyword", ["anyOf", "not"])
async def test_a_long_reply_described_at_each_level_on_the_way_back_takes_a_few_milliseconds(
    monkeypatch, route, keyword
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

    assert await _ask(app, route, chain_of(keyword)) == reply
    assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    ("reply", "depth"),
    [*DEEP_REPLIES.values(), *AMPLIFIED_REPLIES.values()],
    ids=[*DEEP_REPLIES, *AMPLIFIED_REPLIES],
)
async def test_a_deeply_nested_reply_described_in_an_error_takes_a_few_milliseconds(
    monkeypatch, caplog, route, reply, depth
):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    production_limits(monkeypatch, wall=False)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    taken = time_checks(monkeypatch)
    # The schema describes the reply twice in one step, where the time was not
    # checked, in time in proportion to its length times its depth: up to
    # some 290 ms a request.
    upstream.answer(reply)
    gc.collect()

    assert await _ask(app, route, DESCRIBED_TWICE) == reply
    assert unchecked_reasons(caplog.records) == nested_too_deep(reply, depth)
    assert sum(taken) < MOST_CHECK_SECONDS


@pytest.mark.parametrize("route", ROUTES)
async def test_a_miss_64_deep_is_asked_again_and_a_reply_nested_deeper_is_returned_as_it_is(
    monkeypatch, caplog, route
):
    caplog.set_level(logging.INFO, logger=structured_output.__name__)
    upstream = _Upstream()
    app = _app(monkeypatch, upstream)
    at_the_limit, past_it = ('{"a": ' * (n - 1) + "{}" + "}" * (n - 1) for n in (64, 65))

    upstream.answer(at_the_limit, '"ok"')

    assert await _ask(app, route, {"type": "string"}) == '"ok"'
    assert upstream.calls == 2
    assert unchecked_reasons(caplog.records) == []

    upstream.answer(past_it)

    assert await _ask(app, route, {"type": "string"}) == past_it
    assert upstream.calls == 1
    assert unchecked_reasons(caplog.records) == ["reply nested more than 64 deep for its length"]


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


@pytest.mark.parametrize("route", ROUTES)
async def test_a_schema_is_still_applied_in_full_after_another_callers_costly_requests(
    monkeypatch, route
):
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

        for levels in range(max(1, refused - 64), refused):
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
