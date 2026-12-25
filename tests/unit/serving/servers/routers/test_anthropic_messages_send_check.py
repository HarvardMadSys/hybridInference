"""A connection a Messages request opened does not hold that request's prompt.

A connection keeps the context it was opened in until it closes, and the pool reuses it
for later requests. The check that is repeated right before a send is published in that
context, so it carries the prompt's size and not the prompt.
"""

from __future__ import annotations

import contextvars
import gc
import json
from typing import Any

import pytest

from serving.utils import context as req_ctx, tokens
from tests.fixtures.routing_runtime import (
    KEY,
    MESSAGES_PATH,
    MODEL_ID,
    ControlledAdapter,
    completions_client,
    make_default_world,
    seed_cloud_candidate,
)

pytestmark = pytest.mark.unit

PROMPT = "the prompt of one request to the Messages endpoint"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_connection_does_not_keep_the_prompt_it_was_opened_for(
    stream: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failed load is logged, and pytest keeps the record with the request in its traceback.
    monkeypatch.setattr(tokens, "_get_tiktoken_encoding", lambda: None)
    connections: list[contextvars.Context] = []

    def opens(adapter: ControlledAdapter) -> None:
        req_ctx.validate_upstream_send(adapter, api_key=KEY)
        connections.append(contextvars.copy_context())

    async def answer(adapter: ControlledAdapter, _messages: Any, _params: Any) -> dict[str, Any]:
        opens(adapter)
        return {
            "id": "chatcmpl-1",
            "choices": [{"index": 0, "message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10},
        }

    async def answer_stream(adapter: ControlledAdapter, _messages: Any, _params: Any) -> Any:
        opens(adapter)
        yield {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}

    services, db, _store, rec = make_default_world(
        adapter_factory=lambda _kind, cfg: ControlledAdapter(
            cfg, on_chat=answer, on_stream=answer_stream
        )
    )
    seed_cloud_candidate(db, route_id=f"{MODEL_ID}:cloud-9101", port=9101)
    assert await rec.reconcile_model(MODEL_ID) is not None

    async with completions_client(services, include_messages=True) as client:
        body = {
            "model": MODEL_ID,
            "max_tokens": 8,
            "stream": stream,
            "messages": [{"role": "user", "content": PROMPT}],
        }
        # As bytes: the test's own message is not one the gateway keeps.
        response = await client.post(MESSAGES_PATH, content=json.dumps(body))
        del body

    assert response.status_code == 200, response.text
    assert len(connections) == 1
    gc.collect()
    # The collector does not track a message, a dict of strings, but does the list it is in.
    lists = [held for held in gc.get_objects() if type(held) is list]
    messages = [message for held in lists for message in held if type(message) is dict]
    assert [m for m in messages if PROMPT in (m.get("content"), m.get("text"))] == []
