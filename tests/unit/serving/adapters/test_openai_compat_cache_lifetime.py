"""The prompt-cache lifetime an OpenAI-compatible route forwards: five minutes.

``input_cache_writes`` is the price of a five-minute write. A chat request's
cache marker that asks for another ``ttl`` is refused before anything is sent,
in the words ``/v1/messages`` uses. A marker the route drops is not looked at.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from serving.adapters.anthropic import ServerToolRefused
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter

pytestmark = pytest.mark.unit

HOUR = {"type": "ephemeral", "ttl": "1h"}
QUESTION = {"role": "user", "content": "hi"}


def _part(marker: Any) -> dict[str, Any]:
    return {"type": "text", "text": "hi", "cache_control": marker}


def _tool(**extra: Any) -> dict[str, Any]:
    return {"type": "function", "function": {"name": "look"}, **extra}


def _after_a_call(**extra: Any) -> list[dict[str, Any]]:
    """A conversation whose assistant turn called a tool; *extra* goes on the call."""
    call = {"id": "c1", "type": "function", "function": {"name": "look", "arguments": "{}"}}
    return [
        QUESTION,
        {"role": "assistant", "tool_calls": [{**call, **extra}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
    ]


async def _send(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    stream: bool = False,
    images: bool = True,
    supports_tools: bool = True,
) -> dict[str, Any]:
    """Serve one chat request on a route, and return the body it posted upstream."""
    sent: list[dict[str, Any]] = []

    async def json_post(*, json: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        sent.append(json)
        message = {"role": "assistant", "content": "ok"}
        return {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}

    async def stream_post(*, json: dict[str, Any], **_kwargs: Any):
        sent.append(json)
        yield 'data: {"choices": [{"index": 0, "delta": {"content": "ok"}}]}\n\n'
        yield 'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}\n\n'
        yield "data: [DONE]\n\n"

    adapter = OpenAICompatAdapter(
        ModelConfig(
            id="m",
            name="m",
            provider="openrouter",
            base_url="https://provider.example/v1",
            api_key="sk-test",
            input_modalities=["text", "image"] if images else ["text"],
            supports_tools=supports_tools,
        )
    )
    adapter.http = SimpleNamespace(json_post=json_post, stream_post=stream_post)
    try:
        if stream:
            async for _chunk in adapter.stream_chat_completion(messages, tools=tools):
                pass
        else:
            await adapter.chat_completion(messages, tools=tools)
    except ServerToolRefused:
        assert sent == [], "refused after it was sent"
        raise
    (body,) = sent
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("messages", "tools", "images", "where"),
    [
        pytest.param(
            [{"role": "user", "content": [_part({"type": "ephemeral"}), _part(HOUR)]}],
            None,
            True,
            "messages.0.content.1.cache_control",
            id="content-part",
        ),
        pytest.param(
            [{"role": "user", "content": _part(HOUR)}],
            None,
            True,
            "messages.0.content.cache_control",
            id="content-of-one-part",
        ),
        # A text-only route sends tools and calls as given too.
        pytest.param(
            [QUESTION],
            [_tool(), _tool(cache_control=HOUR)],
            False,
            "tools.1.cache_control",
            id="tool",
        ),
        pytest.param(
            [QUESTION],
            [_tool(function={"name": "look", "cache_control": HOUR})],
            False,
            "tools.0.function.cache_control",
            id="function",
        ),
        pytest.param(
            _after_a_call(cache_control=HOUR),
            None,
            False,
            "messages.1.tool_calls.0.cache_control",
            id="tool-call",
        ),
        # Named where the caller put it, though the route joins the system messages.
        pytest.param(
            [
                {"role": "system", "content": "a"},
                {"role": "system", "content": "b"},
                {"role": "user", "content": [_part(HOUR)]},
            ],
            None,
            True,
            "messages.2.content.0.cache_control",
            id="after-joined-messages",
        ),
    ],
)
async def test_another_lifetime_is_refused_before_anything_is_sent(messages, tools, images, where):
    with pytest.raises(ServerToolRefused) as refused:
        await _send(messages, tools, images=images)

    assert refused.value.status == 400
    assert refused.value.message == (
        f"`{where}.ttl` '1h' is not available through this gateway, which bills cache writes at "
        "the five-minute rate only. Leave `ttl` out for the default five minutes."
    )


@pytest.mark.asyncio
async def test_a_stream_with_another_lifetime_is_refused_too():
    with pytest.raises(ServerToolRefused, match=r"`tools\.0\.cache_control\.ttl` '1h'"):
        await _send([QUESTION], [_tool(cache_control=HOUR)], stream=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("marker", "stream"),
    [
        ({"type": "ephemeral"}, False),
        ({"type": "ephemeral", "ttl": "5m"}, False),
        ({"type": "ephemeral", "ttl": None}, False),
        ({"type": "ephemeral"}, True),
    ],
    ids=["no-ttl", "five-minutes", "null-ttl", "no-ttl-stream"],
)
async def test_the_priced_lifetime_is_forwarded_as_sent(marker, stream):
    messages = [{"role": "user", "content": [_part(marker)]}]
    tools = [_tool(cache_control=marker)]

    body = await _send(messages, tools, stream=stream)

    assert (body["messages"], body["tools"]) == (messages, tools)


@pytest.mark.asyncio
async def test_a_marker_the_route_drops_refuses_nothing():
    """A text-only route sends a message's text alone; one without tools sends no tools."""
    messages = [{"role": "user", "content": [_part(HOUR)]}]

    body = await _send(messages, [_tool(cache_control=HOUR)], images=False, supports_tools=False)

    assert body["messages"] == [QUESTION]
    assert "tools" not in body


@pytest.mark.asyncio
async def test_the_callers_own_values_are_not_markers():
    """A function's schema, and a call's arguments sent as an object, hold the caller's data."""
    data = {"cache_control": HOUR}
    schema = {"type": "object", "properties": {"cache_control": {"ttl": "1h"}}, "default": data}
    tools = [_tool(function={"name": "look", "parameters": schema})]
    messages = _after_a_call(function={"name": "look", "arguments": data})

    body = await _send(messages, tools)

    assert body["tools"] == tools
