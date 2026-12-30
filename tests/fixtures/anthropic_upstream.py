"""A recorded Anthropic upstream, a native request through ``AnthropicAdapter``, and Claude Code's.

They lived in ``tests/unit/serving/adapters/test_anthropic_server_tools.py``. The
modules that test what the native passthrough refuses, at the adapter and at
``/v1/messages``, share them from here, with the requests Claude Code was
recorded sending (:data:`CLAUDE_CODE_REQUESTS`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from serving.adapters.anthropic import AnthropicAdapter
from serving.adapters.base import ModelConfig
from serving.http import AsyncHTTPClient

#: What the recorded upstream answers a non-streamed request with.
MESSAGE: dict[str, Any] = {
    "id": "msg_recorded",
    "type": "message",
    "role": "assistant",
    "model": "claude-x",
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


def sse(*events: dict[str, Any]) -> bytes:
    """*events* as a provider streams them: each an ``event:`` line and a ``data:`` line."""
    return b"".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode() for event in events
    )


#: What it answers a streamed request with: the same message, as events.
STREAM = sse(
    {
        "type": "message_start",
        "message": {**MESSAGE, "content": [], "stop_reason": None, "usage": MESSAGE["usage"]},
    },
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 1},
    },
    {"type": "message_stop"},
)


def native_config() -> ModelConfig:
    """A route to Anthropic's API, as the native passthrough serves it."""
    return ModelConfig(
        id="claude-x",
        name="Claude X",
        provider="anthropic",
        base_url="https://api.anthropic.com",
        api_key="sk-ant-test",
        provider_model_id="claude-x",
    )


def native_body(**extra: Any) -> dict[str, Any]:
    """A minimal Messages request, with *extra* fields."""
    return {
        "model": "claude-x",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }


def record_upstream(
    monkeypatch: Any,
    *,
    message: dict[str, Any] = MESSAGE,
    stream: bytes | list[bytes] = STREAM,
) -> list[dict[str, Any]]:
    """Answer every upstream call with *message* or *stream*, and record it.

    A list as *stream* is the reads it arrives in. Returns the list each call's
    ``json`` body and ``headers`` are appended to: empty when nothing was sent.
    """
    sent: list[dict[str, Any]] = []
    reads = [stream] if isinstance(stream, bytes) else stream

    async def json_post(self, url, json=None, headers=None, **_kw):
        sent.append({"json": json, "headers": headers})
        return dict(message)

    class _Content:
        async def iter_any(self):
            for read in reads:
                yield read

    class _Resp:
        status = 200
        content = _Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

    class _Session:
        def post(self, url, json=None, headers=None, timeout=None):
            sent.append({"json": json, "headers": headers})
            return _Resp()

    async def ensure_session(self):
        return _Session()

    monkeypatch.setattr(AsyncHTTPClient, "json_post", json_post)
    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", ensure_session)
    return sent


async def call_native(stream: bool, body: dict[str, Any], headers: dict[str, str] | None = None):
    """Send *body* through the adapter's native passthrough, streamed or not."""
    adapter = AnthropicAdapter(native_config())
    if stream:
        return [
            chunk
            async for chunk in adapter.stream_messages(
                {**body, "stream": True}, request_id="r", extra_headers=headers
            )
        ]
    return await adapter.messages(body, request_id="r", extra_headers=headers)


#: Requests Claude Code sent, recorded at a loopback server standing in for the
#: gateway's ``/anthropic`` (each file's ``captured_with`` names the build and
#: the command): ``betas.json`` holds the ``anthropic-beta`` header each build
#: sent for each model tried, every other file one whole request, the turn that
#: returns a tool's result, with its path and headers, and ``sessions/`` every
#: request of whole sessions (:data:`CLAUDE_CODE_SESSIONS`). To record another
#: build, run it with ``ANTHROPIC_BASE_URL`` pointing at such a server and keep
#: what it sends, its long strings shortened and its identifiers replaced.
CLAUDE_CODE_REQUESTS = Path(__file__).resolve().parent / "claude_code_requests"
#: Every Messages request of one Claude Code session, in the order it sent them,
#: each with the answer it got (``answered``). The server standing in for the
#: gateway refused what the gateway's native passthrough refuses, with the
#: gateway's own 400 and message, and answered the rest; what Claude Code sent
#: next is what it sent after that answer. Like a provider that does not run
#: the review of tool calls that the ``safeguards`` field asks for, it returned
#: no ``safeguard_results``: what Claude Code does with the review's verdicts is
#: not recorded here, only what it does without them.
CLAUDE_CODE_SESSIONS = CLAUDE_CODE_REQUESTS / "sessions"


def claude_code_requests() -> dict[str, dict[str, Any]]:
    """The whole requests recorded, by name (``2.1.341-claude-opus-5-5``).

    Each has the ``path`` it was sent to, its ``anthropic-version`` and
    ``anthropic-beta`` headers and its JSON ``body``.
    """
    return {
        path.stem: json.loads(path.read_text())
        for path in sorted(CLAUDE_CODE_REQUESTS.glob("*.json"))
        if path.name != "betas.json"
    }


def claude_code_betas() -> dict[str, str]:
    """Every ``anthropic-beta`` header recorded, by build and model (``2.1.42 claude-opus-4-6``)."""
    recorded = json.loads((CLAUDE_CODE_REQUESTS / "betas.json").read_text())
    return {
        f"{build} {model}": sent["anthropic-beta"]
        for build, models in recorded.items()
        if isinstance(models, dict)
        for model, sent in models.items()
    }


def claude_code_sessions(group: str = "") -> dict[str, dict[str, Any]]:
    """The sessions recorded in *group*, by name (``2.1.341-auto-interactive-claude-opus-5-5``).

    Each has its ``requests`` in the order they were sent: the ``path``, the
    ``anthropic-version`` and ``anthropic-beta`` headers, the JSON ``body``, and
    how it was ``answered``: its ``status``, and the ``message`` of a refusal or
    what an answered request was ``sent_for`` (the ``conversation``, a ``side``
    request such as a title, or the ``auto-mode classifier``).

    The groups: ``""``, Claude Code with default settings; ``settings``, with the
    environment variables in each session's ``settings``; ``unserved``, through a
    stand-in that served only the models in ``served`` and answered a request for
    any other with the gateway's 404, with the environment variables in
    ``settings`` where a session has them; ``beta-refused``, through a stand-in that
    also refused every beta of the families in ``unreviewed``, as the gateway
    refuses a beta it has not reviewed. A run of ``claude -p`` has its
    ``exit_status``.
    """
    return {
        path.stem: json.loads(path.read_text())
        for path in sorted((CLAUDE_CODE_SESSIONS / group).glob("*.json"))
    }


def claude_code_session_requests() -> list[tuple[str, dict[str, Any]]]:
    """Every request of the sessions the gateway answers as recorded, named by session and place.

    The sessions of the groups ``""`` and ``settings``: the gateway refuses or
    forwards each of their requests as the stand-in did.
    """
    return [
        (f"{name}#{index}", request)
        for group in ("", "settings")
        for name, session in claude_code_sessions(group).items()
        for index, request in enumerate(session["requests"])
    ]


def claude_code_requests_with_thinking_off() -> list[tuple[str, dict[str, Any]]]:
    """What Claude Code sends once its user has switched thinking off: a turn and a title.

    Both disable thinking and name an effort (``xhigh`` and ``high``). The title is
    as recorded, from the session whose title goes without thinking whatever the
    user chose. The turn, from the same session, is changed as the client then
    changes it: thinking disabled, and no ``context_management``, which only
    edits thinking blocks.
    """
    turn, title = next(
        session["requests"][:2]
        for session in claude_code_sessions().values()
        if {"thinking", "output_config"} <= session["requests"][1]["body"].keys()
    )
    body = {**turn["body"], "thinking": {"type": "disabled"}}
    del body["context_management"]
    return [("turn", {**turn, "body": body}), ("title", title)]
