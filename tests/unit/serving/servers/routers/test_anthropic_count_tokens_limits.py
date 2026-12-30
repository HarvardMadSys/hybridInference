"""/v1/messages/count_tokens is bounded: its own per-user slots, and counting off the loop."""

from __future__ import annotations

import asyncio
import threading

import pytest

from serving.protocols.anthropic import token_count as anthropic_token_count
from serving.servers.concurrency import (
    COUNT_TOKENS_USER_CONCURRENCY_LIMIT,
    UserConcurrencyLimiter,
    static_limits_provider,
)
from serving.utils.tokens import estimate_text_tokens
from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

MODEL = "glm-4.7"
AUTH = {"Authorization": f"Bearer {ANTHROPIC_TEST_API_KEY}"}
SENTENCES = "I should read the file before answering, then report what it says. " * 20
CHINESE = "我应该先读这个文件再回答问题。" * 20


def _body(text: str = "Count the tokens in this sentence please.") -> dict:
    return {
        "model": MODEL,
        "system": [{"type": "text", "text": "You are helpful."}],
        "messages": [{"role": "user", "content": text}],
        "tools": [
            {
                "name": "Read",
                "description": "Read a file from the local filesystem.",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            }
        ],
    }


@pytest.mark.asyncio
async def test_count_tokens_takes_a_per_user_slot_of_its_own(
    anthropic_test_client, anthropic_app_services, monkeypatch
):
    limiter = UserConcurrencyLimiter(
        static_limits_provider({"free": 1, "pro": 1, "internal": 1, "admin": 1})
    )
    anthropic_app_services.user_concurrency_limiter = limiter
    release = threading.Event()
    started = threading.Semaphore(0)

    def held(body):
        started.release()
        release.wait(timeout=5)
        return 1

    monkeypatch.setattr(anthropic_token_count, "_count_request_tokens", held)

    async def count():
        return await anthropic_test_client.post(
            "/v1/messages/count_tokens", json=_body(), headers=AUTH
        )

    in_flight = [asyncio.create_task(count()) for _ in range(COUNT_TOKENS_USER_CONCURRENCY_LIMIT)]
    deadline = asyncio.get_running_loop().time() + 5
    while limiter._slots.get("test-user:count_tokens") is None or (
        limiter._slots["test-user:count_tokens"].in_use < COUNT_TOKENS_USER_CONCURRENCY_LIMIT
    ):
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)

    try:
        refused = await count()
        assert refused.status_code == 429
        assert refused.json()["type"] == "error"
        assert refused.json()["error"]["type"] == "rate_limit_error"
        # The inference budget (a limit of 1 here) was never touched.
        assert "test-user" not in limiter._slots
    finally:
        release.set()
    for task in in_flight:
        assert (await task).status_code == 200
    assert limiter._slots["test-user:count_tokens"].in_use == 0


@pytest.mark.asyncio
async def test_a_huge_prompt_is_counted_within_the_tokenizer_budget(
    anthropic_test_client, monkeypatch
):
    seen: dict[str, int] = {}
    count = anthropic_token_count.estimate_prompt_tokens_bounded

    def spy(messages, *, max_chars, extra_texts=()):
        seen["max_chars"] = max_chars
        return count(messages, max_chars=max_chars, extra_texts=extra_texts)

    monkeypatch.setattr(anthropic_token_count, "estimate_prompt_tokens_bounded", spy)
    response = await anthropic_test_client.post(
        "/v1/messages/count_tokens", json=_body("word " * 600_000), headers=AUTH
    )

    assert response.status_code == 200
    assert seen["max_chars"] == anthropic_token_count.COUNT_TOKENS_MAX_CHARS
    # Three million characters, sampled: still close to their ~600k tokens.
    assert 550_000 < response.json()["input_tokens"] < 650_000


@pytest.mark.asyncio
async def test_a_lower_per_user_override_caps_count_tokens_too():
    from unittest.mock import MagicMock

    from fastapi import HTTPException

    from serving.servers.concurrency import enforce_count_tokens_concurrency

    limiter = UserConcurrencyLimiter(static_limits_provider({"free": 3}))
    user = {"user_id": "u1", "role": "free", "max_concurrent_requests": 1}
    request = MagicMock()
    request.url.path = "/v1/messages/count_tokens"

    first = enforce_count_tokens_concurrency(request, user, limiter)
    await first.__anext__()
    second = enforce_count_tokens_concurrency(request, user, limiter)
    with pytest.raises(HTTPException) as refused:
        await second.__anext__()
    assert refused.value.status_code == 429
    assert refused.value.detail["error"]["limit"] == 1
    await first.aclose()
    assert limiter._slots["u1:count_tokens"].in_use == 0


def _write(text: str) -> dict:
    return {"type": "tool_use", "id": "t1", "name": "Write", "input": {"content": text}}


@pytest.mark.parametrize(
    ("block", "text"),
    [
        # Earlier thinking reaches an OpenAI-backed upstream as reasoning (#2137).
        ({"type": "thinking", "thinking": SENTENCES, "signature": ""}, SENTENCES),
        (_write(SENTENCES), SENTENCES),
        (_write(CHINESE), CHINESE),
    ],
    ids=["thinking", "tool-call", "tool-call-in-chinese"],
)
def test_count_tokens_counts_what_an_earlier_turn_sent_back(block, text):
    def conversation(*assistant_blocks: dict) -> dict:
        body = _body()
        body["messages"] = [
            {"role": "user", "content": "What is in a.txt?"},
            {
                "role": "assistant",
                "content": [*assistant_blocks, {"type": "text", "text": "Hello."}],
            },
            {"role": "user", "content": "Thanks."},
        ]
        return body

    without = anthropic_token_count._count_request_tokens(conversation())
    added = anthropic_token_count._count_request_tokens(conversation(block)) - without

    # Its text once, and a few tokens for the call around it.
    assert 0 <= added - estimate_text_tokens(text) <= 10


def test_count_tokens_counts_tool_definitions_as_written():
    """Escaped to ASCII, a Chinese description would count several times its tokens."""
    description = "查询一个城市的天气预报。" * 20
    body = _body()
    without = anthropic_token_count._count_request_tokens(_body())
    body["tools"][0]["description"] += description

    added = anthropic_token_count._count_request_tokens(body) - without

    assert added == pytest.approx(estimate_text_tokens(description), abs=2)


def test_count_tokens_counts_a_document_sent_as_text():
    text = "Refunds are paid within five working days of the request. " * 20
    with_document = _body()
    with_document["messages"] = [
        {
            "role": "user",
            "content": [
                {"type": "document", "source": {"type": "text", "data": text}},
                {"type": "text", "text": "Sum it up."},
            ],
        }
    ]
    as_text = _body()
    as_text["messages"] = [{"role": "user", "content": f"{text}\n\nSum it up."}]

    counted = anthropic_token_count._count_request_tokens(with_document)

    assert counted == anthropic_token_count._count_request_tokens(as_text)
    assert counted >= 200
