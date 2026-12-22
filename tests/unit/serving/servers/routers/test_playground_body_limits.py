"""The playground bounds a body before decoding it, and its lists where it validates them.

Its routes read the body under the caller's admission, as the API does, and
refuse one that holds more JSON values than a request needs before decoding
it. The chat route validates the decoded body against its own model, whose
lists stop at the public routes' limits instead of costing an error each.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from serving.protocols.request_limits import MAX_MESSAGES, MAX_TOOLS
from serving.servers.concurrency import UserConcurrencyLimiter, static_limits_provider
from serving.servers.routers.playground import PlaygroundChatRequest
from tests.fixtures.playground import INTERNAL, _client, _Deployment
from tests.fixtures.request_bodies import record_decodes, with_too_many_values

_HI = [{"role": "user", "content": "hi"}]


class _NoneExempt:
    """An exemption resolver: the admission reads the model before it takes a slot."""

    async def is_exempt(self, model: str) -> bool:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("model_first", [False, True], ids=["slot-first", "model-first"])
@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/internal/playground/chat", {"model": "open-model", "messages": _HI}),
        ("/internal/playground/responses", {"model": "open-model", "input": _HI}),
        (
            "/internal/playground/messages",
            {"model": "open-model", "max_tokens": 64, "messages": _HI},
        ),
    ],
    ids=["chat", "responses", "messages"],
)
async def test_a_body_of_too_many_values_is_refused_before_it_is_decoded(
    monkeypatch: pytest.MonkeyPatch, path: str, payload: dict[str, Any], model_first: bool
) -> None:
    deployment = _Deployment()
    limiter = UserConcurrencyLimiter(static_limits_provider({"internal": 8}))
    decoded = record_decodes(monkeypatch)
    async with _client(
        deployment,
        INTERNAL,
        limiter=limiter,
        concurrency_resolver=_NoneExempt() if model_first else None,
    ) as client:
        response = await client.post(
            path,
            content=with_too_many_values(payload),
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 413
    error = response.json()["detail"]["error"]
    assert (error["type"], error["code"]) == ("request_too_large", 413)
    assert decoded == []
    assert deployment.calls == 0
    assert all(slot.in_use == 0 for slot in limiter._slots.values())


@pytest.mark.parametrize(
    ("field", "limit", "item"),
    [("messages", MAX_MESSAGES, 0), ("tools", MAX_TOOLS, 0)],
    ids=["messages", "tools"],
)
def test_a_list_past_its_limit_is_one_error_however_long(field: str, limit: int, item: Any):
    """Each item here is invalid; validated one by one they would cost an error each."""
    body: dict[str, Any] = {"model": "m", "messages": [], field: [item] * (limit * 20)}

    with pytest.raises(ValidationError) as caught:
        PlaygroundChatRequest.model_validate(body)

    [error] = caught.value.errors()
    assert (error["type"], error["loc"]) == ("too_long", (field,))


def test_a_list_at_its_limit_is_still_valid():
    body = {"model": "m", "messages": _HI * MAX_MESSAGES, "tools": [{}] * MAX_TOOLS}

    request = PlaygroundChatRequest.model_validate(body)

    assert (len(request.messages), len(request.tools or [])) == (MAX_MESSAGES, MAX_TOOLS)


@pytest.mark.asyncio
async def test_the_chat_route_answers_a_list_past_its_limit_with_one_422() -> None:
    deployment = _Deployment()
    async with _client(deployment, INTERNAL) as client:
        response = await client.post(
            "/internal/playground/chat",
            json={"model": "open-model", "messages": _HI * (MAX_MESSAGES + 1)},
        )

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert (error["type"], error["loc"]) == ("too_long", ["body", "messages"])
    assert deployment.calls == 0
