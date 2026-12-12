"""A ``PostgresLogStore`` over a mocked pool that captures the ``api_logs`` insert it runs:
``_store_with_capture`` returns the store and its connection, ``_log`` logs one request
through it, and ``logged_content`` reads back the content that insert stored.

They lived in ``tests/unit/serving/storage/test_served_model_logging.py``, which other
test modules imported. Imported from a test module, the helpers loaded a second copy of
it; from here there is one.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from serving.storage.log_content import RING_PARAM_COUNT
from serving.storage.postgres_log import PostgresLogStore

#: Where each writer's ``api_logs`` content columns are among the insert's
#: arguments, ``(sql, $1, $2, ...)``: the same placeholders in both writers.
PROMPT_ARG, RESPONSE_ARG, REQUEST_PAYLOAD_ARG, TOOLS_ARG = 18, 19, 20, 26


def _store_with_capture():
    conn = MagicMock()
    conn.execute = AsyncMock(return_value="INSERT 0 1")
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=conn)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    return PostgresLogStore(pool, store_full_prompts=True), conn


async def _log(store, **overrides):
    base = {
        "request_id": "req-1",
        "model_id": "glm-5.1",
        "provider": "zhipu",
        "prompt": [{"role": "user", "content": "hi"}],
        "response": {"message": {"content": "ok"}},
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        "latency_ms": 10,
        "status_code": 200,
    }
    base.update(overrides)
    await store.log_request(**base)


def in_ring(args: tuple[Any, ...]) -> bool:
    """Whether a captured insert stored its content in the content ring."""
    return "ring_content AS" in args[0]


def logged_content(args: tuple[Any, ...]) -> dict[str, Any]:
    """What a captured insert stored as ``prompt``, ``response``, ``request_payload`` and ``tools``.

    The values the row's columns would hold, whether the insert put them there
    or in the content ring: the ring's prompt is put back together as
    ``api_logs_full`` does it, its messages joined with ``", "`` in brackets.
    """
    if not in_ring(args):
        return {
            "prompt": args[PROMPT_ARG],
            "response": args[RESPONSE_ARG],
            "request_payload": args[REQUEST_PAYLOAD_ARG],
            "tools": args[TOOLS_ARG],
        }
    for index in (PROMPT_ARG, RESPONSE_ARG, REQUEST_PAYLOAD_ARG, TOOLS_ARG):
        assert args[index] is None, f"${index} holds content the ring also holds"
    (
        _user_key,
        hashes,
        bodies,
        prompt_hashes,
        prompt_text,
        _tool_set_hash,
        tools,
        response,
        request_payload,
    ) = args[-RING_PARAM_COUNT:]
    by_hash = dict(zip(hashes, bodies, strict=True))
    prompt = (
        "[" + ", ".join(by_hash[h] for h in prompt_hashes) + "]"
        if prompt_hashes is not None
        else prompt_text
    )
    return {
        "prompt": prompt,
        "response": response,
        "request_payload": request_payload,
        "tools": tools,
    }
