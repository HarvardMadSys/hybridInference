"""What /v1/chat/completions promises a caller, checked through the real route.

The gateway runs in process (httpx ``ASGITransport``) with its real auth
dependency, router and request handling; only the upstream is a recording fake.
Each test is about the gateway's own behaviour, so no provider is contacted:

- ``X-Route-Pin`` forces a backend for admins only; anyone else's is ignored.
- Every sampling and tool parameter a caller sets reaches the adapter, except
  ``logprob_token_ids`` a route that may serve the request would drop: that
  request is a 400 before any adapter is called.
- Tools are the client's to run. Any other type of tool is a 400 before any
  adapter is called.
- A file named by its ``file_id`` is a 400 before any adapter is called; a file
  sent inline reaches the adapter as it came.
- A malformed ``usage`` block from an upstream does not fail a request that
  succeeded: an unreadable count is billed as 0 and logged.
- When the gateway buffers an upstream stream for a non-streaming caller, an
  upstream failure after the first keepalive byte still ends in an error body.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from openai.types import CompletionUsage

from routing.routers import FixedRouter, ProviderPinError
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.config import provider_names
from serving.servers.auth import verify_api_key
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import completions
from serving.servers.routers.completions_cost import CostTracker
from serving.storage.utils import billable_output_tokens
from serving.stream import done_sentinel

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

pytestmark = pytest.mark.asyncio

_MODEL = "contract-model"
_HI = [{"role": "user", "content": "Hi"}]


class RecordingAdapter(BaseAdapter):
    """A fake upstream that records what it was asked and answers as told.

    Like an OpenAI-compatible adapter, it forwards ``logprob_token_ids`` on a
    route whose ``supported_params`` name them; ``declares`` lists the
    parameters this route's do, beyond the defaults.
    """

    forwards_logprob_token_ids = True

    def __init__(
        self,
        provider: str,
        *,
        usage: dict[str, Any] | None = None,
        stream_script: list[Any] | None = None,
        declares: tuple[str, ...] = ("logprobs", "top_logprobs", "logprob_token_ids"),
        route_metadata: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            ModelConfig(
                id=_MODEL,
                name=_MODEL,
                provider=provider,
                base_url=f"http://{provider}.test",
                context_length=8192,
                max_output_length=4096,
                supported_params=["temperature", "top_p", "max_tokens", *declares],
                route_metadata=route_metadata or {},
            )
        )
        self.calls: list[dict[str, Any]] = []
        self.messages: list[list[dict[str, Any]]] = []
        self._usage = usage
        # Items yielded in order; a float sleeps, an exception is raised.
        self._stream_script = stream_script

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        self.calls.append(params)
        self.messages.append(messages)
        response = self.format_response(content=f"from {self.config.provider}", model=_MODEL)
        if self._usage is not None:
            response["usage"] = self._usage
        return response

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[dict[str, Any] | str, None]:
        self.calls.append(params)
        self.messages.append(messages)
        script = self._stream_script or [
            self.format_stream_chunk(model=_MODEL, content=f"from {self.config.provider}"),
            done_sentinel(),
        ]
        for item in script:
            if isinstance(item, float):
                await asyncio.sleep(item)
            elif isinstance(item, BaseException):
                raise item
            else:
                yield item


def _user(*, admin: bool) -> dict[str, Any]:
    return {
        "user_id": "u-admin" if admin else "u-member",
        "user_name": "admin" if admin else "member",
        "role": "admin" if admin else "pro",
        "authenticated": True,
        "quota_remaining_cost_usd": 100.0,
        "is_admin": admin,
    }


def _app(
    monkeypatch,
    adapters: list[BaseAdapter],
    *,
    user: dict[str, Any] | None = None,
    force_streaming: bool = False,
    log_store: Any = None,
) -> FastAPI:
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    router = FixedRouter()
    router.register_route(_MODEL, [(adapter, 1.0) for adapter in adapters])
    runtime_settings = MagicMock()
    runtime_settings.get_bool = AsyncMock(return_value=force_streaming)
    app = FastAPI()
    app.state.services = AppServices(  # type: ignore[attr-defined]
        router=router, log_store=log_store, runtime_settings=runtime_settings
    )
    install_error_handlers(app)
    app.include_router(completions.router)
    if user is not None:
        app.dependency_overrides[verify_api_key] = lambda: user
    return app


async def _post(app: FastAPI, *, headers: dict[str, str] | None = None, **body: Any):
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/v1/chat/completions",
            json={"model": _MODEL, "messages": _HI, **body},
            headers=headers or {},
        )


# --- X-Route-Pin -------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
async def test_an_admin_pin_to_an_unknown_backend_is_a_clean_400(monkeypatch, stream):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha], user=_user(admin=True))

    response = await _post(app, headers={"X-Route-Pin": "ghost"}, stream=stream)

    assert response.status_code == 400
    assert "ghost" in response.text
    assert alpha.calls == []


async def test_a_pin_to_an_assigned_kind_reaches_its_provider(monkeypatch):
    monkeypatch.setattr(provider_names, "_PROVIDER_BY_KIND", {"beta_plan": "beta"})
    alpha, beta = RecordingAdapter("alpha"), RecordingAdapter("beta")
    app = _app(monkeypatch, [alpha, beta], user=_user(admin=True))

    for _ in range(4):
        assert (await _post(app, headers={"X-Route-Pin": "beta_plan"})).status_code == 200

    assert (len(alpha.calls), len(beta.calls)) == (0, 4)


async def test_with_auth_disabled_the_caller_is_an_admin_and_may_pin(monkeypatch):
    """By design (``verify_api_key``): no auth means an anonymous admin.

    Recorded here so that changing it is a decision, not a side effect.
    """
    alpha, beta = RecordingAdapter("alpha"), RecordingAdapter("beta")
    app = _app(monkeypatch, [alpha, beta])  # the real dependency, auth off

    for _ in range(4):
        assert (await _post(app, headers={"X-Route-Pin": "beta"})).status_code == 200
    assert (await _post(app, headers={"X-Route-Pin": "ghost"})).status_code == 400

    assert (len(alpha.calls), len(beta.calls)) == (0, 4)


async def test_a_pin_the_router_cannot_honour_at_dispatch_is_a_400(monkeypatch):
    """The backend exists but cannot be dispatched to (e.g. its circuit is open)."""
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha], user=_user(admin=True))
    router = app.state.services.router

    async def _refuse(*_args, **_kwargs):
        raise ProviderPinError("Pinned provider 'alpha' not found for model contract-model")

    monkeypatch.setattr(router, "chat_completion", _refuse)

    response = await _post(app, headers={"X-Route-Pin": "alpha"})

    assert response.status_code == 400


# --- parameters reach the adapter --------------------------------------------

_PARAMS: dict[str, Any] = {
    "temperature": 0.3,
    "top_p": 0.9,
    "top_k": 40,
    "min_p": 0.05,
    "max_tokens": 64,
    "stop": ["END", "STOP"],
    "seed": 1234,
    "frequency_penalty": 0.5,
    "presence_penalty": -0.25,
    "logprobs": True,
    "top_logprobs": 3,
    "logprob_token_ids": [32, 33],
    "reasoning_effort": "high",
    "thinking": {"type": "enabled", "budget_tokens": 512},
    "tools": [
        {
            "type": "function",
            "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}},
        }
    ],
    "tool_choice": {"type": "function", "function": {"name": "lookup"}},
    "parallel_tool_calls": False,
    "response_format": {"type": "json_object"},
}


@pytest.mark.parametrize("stream", [False, True])
async def test_every_parameter_a_caller_sets_reaches_the_adapter(monkeypatch, stream):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])

    response = await _post(app, stream=stream, **_PARAMS)

    assert response.status_code == 200, response.text
    # The stand-in's reply is not the JSON ``response_format`` asks for, so a
    # non-streaming request is asked again; the first attempt is the caller's.
    received = alpha.calls[0]
    assert {name: received.get(name) for name in _PARAMS} == _PARAMS
    assert received["stream"] is stream


async def test_a_parameter_left_unset_is_not_sent_as_null(monkeypatch):
    """Absent stays absent: a provider may reject an explicit null."""
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])

    response = await _post(app, temperature=0.3)

    assert response.status_code == 200, response.text
    [received] = alpha.calls
    assert received["temperature"] == 0.3
    assert not set(_PARAMS) - {"temperature"} & set(received)


@pytest.mark.parametrize(
    ("tool", "named"),
    [
        ({"type": "web_search"}, "'web_search'"),
        ({"type": "builtin_function", "function": {"name": "f"}}, "'builtin_function'"),
        ({"type": ["function"], "function": {"name": "f"}}, "['function']"),
        ({"name": "f"}, "None"),
    ],
)
async def test_a_tool_the_client_does_not_run_is_a_400(monkeypatch, tool, named):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])

    response = await _post(app, stream=True, tools=[*_PARAMS["tools"], tool])

    assert response.status_code == 400
    assert f"tools.1: tool type {named} is not supported" in response.json()["error"]["message"]
    assert alpha.calls == []


@pytest.mark.parametrize(
    "tool",
    [
        {"type": "custom", "custom": {"name": "f"}},
        {"function": {"name": "f"}},
    ],
)
async def test_a_custom_tool_or_a_function_without_a_type_reaches_the_adapter(monkeypatch, tool):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])

    response = await _post(app, tools=[tool])

    assert response.status_code == 200, response.text
    assert alpha.calls[0]["tools"] == [tool]


# --- files -------------------------------------------------------------------

_QUESTION = {"type": "text", "text": "Summarize this."}
_STORED_IMAGE = {"type": "image", "source": {"type": "file", "file_id": "file-abc"}}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("role", ["user", "tool", "developer"])
@pytest.mark.parametrize(
    "part",
    [
        pytest.param({"type": "file", "file": {"file_id": "file-abc"}}, id="chat"),
        pytest.param(
            {"type": "file", "file": {"file_id": "file-abc", "file_data": "data:,x"}},
            id="beside-inline-data",
        ),
        pytest.param({"type": "input_file", "file_id": "file-abc"}, id="responses"),
        pytest.param({"type": "input_image", "file_id": "file-abc"}, id="responses-image"),
        pytest.param(
            {"type": "document", "source": {"type": "file", "file_id": "file-abc"}}, id="messages"
        ),
        pytest.param(
            {"type": "tool_result", "tool_use_id": "t1", "content": [_STORED_IMAGE]},
            id="tool-result-image",
        ),
        pytest.param(
            {"type": "document", "source": {"type": "content", "content": [_STORED_IMAGE]}},
            id="document-image",
        ),
    ],
)
async def test_a_file_named_by_id_is_a_400_before_any_adapter(monkeypatch, part, role, stream):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])
    message = {"role": role, "content": [_QUESTION, part]}

    response = await _post(app, stream=stream, messages=[*_HI, message])

    assert response.status_code == 400
    refusal = response.json()["error"]["message"]
    assert "messages.1.content: part 1 names a file by file_id" in refusal
    assert "file-abc" not in refusal
    assert alpha.calls == []


async def test_a_file_named_by_id_in_a_bare_part_is_a_400(monkeypatch):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])
    part = {"type": "file", "file": {"file_id": "file-abc"}}

    response = await _post(app, messages=[{"role": "user", "content": part}])

    assert response.status_code == 400
    assert "names a file by file_id" in response.json()["error"]["message"]
    assert alpha.calls == []


@pytest.mark.parametrize(
    "part",
    [
        {
            "type": "file",
            "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,"},
        },
        {"type": "file", "file": {"file_id": None, "file_data": "data:application/pdf;base64,"}},
        {"type": "text", "text": '{"file_id": "file-abc"}'},
    ],
)
async def test_an_inline_file_or_text_about_one_reaches_the_adapter(monkeypatch, part):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])
    messages = [{"role": "user", "content": [_QUESTION, part]}]

    response = await _post(app, messages=messages)

    assert response.status_code == 200, response.text
    assert alpha.messages[0][0]["content"] == [_QUESTION, part]


@pytest.mark.parametrize(
    ("role", "content"),
    [
        pytest.param(
            "assistant",
            [{"type": "tool_use", "id": "t1", "name": "read", "input": {"file_id": "abc"}}],
            id="a-replayed-calls-argument",
        ),
        pytest.param("tool", {"file_id": "abc", "status": "uploaded"}, id="a-tools-result"),
        pytest.param("tool", {"result": {"file_id": "abc"}}, id="nested-in-a-tools-result"),
        pytest.param(
            "assistant",
            [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "read",
                    "input": {"content": [_STORED_IMAGE]},
                }
            ],
            id="a-tools-argument-is-not-a-content-list",
        ),
        pytest.param(
            "user",
            [{"type": "tool_result", "tool_use_id": "t1", "content": _STORED_IMAGE}],
            id="a-tools-object-result-is-not-a-content-list",
        ),
        pytest.param(
            "user",
            [{"type": "tool_result", "tool_use_id": "t1", "content": [{"file_id": "abc"}]}],
            id="a-tools-record-is-not-a-media-part",
        ),
    ],
)
async def test_a_file_id_in_the_callers_own_data_reaches_the_adapter(monkeypatch, role, content):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])

    response = await _post(app, messages=[*_HI, {"role": role, "content": content}])

    assert response.status_code == 200, response.text
    assert alpha.messages[0][1]["content"] == content


async def test_logprob_token_ids_without_logprobs_never_reach_the_adapter(monkeypatch):
    alpha = RecordingAdapter("alpha")
    app = _app(monkeypatch, [alpha])

    response = await _post(app, logprob_token_ids=[32, 33])

    assert response.status_code == 400
    assert "logprob_token_ids needs logprobs set to true" in response.text
    assert alpha.calls == []


# --- logprob_token_ids only where every route takes them ---------------------

_TOKEN_IDS: dict[str, Any] = {"logprobs": True, "logprob_token_ids": [32, 33]}
_UNSUPPORTED = f"Model '{_MODEL}' does not support logprob_token_ids"


class _NativeAdapter(RecordingAdapter):
    """A route whose adapter never forwards the field, as Claude's or Gemini's."""

    forwards_logprob_token_ids = False


@pytest.mark.parametrize("stream", [False, True])
async def test_logprob_token_ids_a_route_would_drop_are_a_400_before_any_adapter(
    monkeypatch, stream
):
    """The route would drop the ids and answer with ordinary logprobs, as on 2026-12-20."""
    alpha = RecordingAdapter("alpha", declares=("logprobs", "top_logprobs"))
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    app = _app(monkeypatch, [alpha], log_store=log_store)

    response = await _post(app, stream=stream, **_TOKEN_IDS)

    # A 400 with a JSON body, not a 200 stream that ends in an error event.
    assert response.status_code == 400
    assert not response.headers["content-type"].startswith("text/event-stream")
    assert response.json()["error"]["message"] == _UNSUPPORTED
    assert alpha.calls == []
    for _ in range(200):
        if log_store.log_request.await_count:
            break
        await asyncio.sleep(0.001)
    logged = log_store.log_request.await_args.kwargs
    assert (logged["status_code"], logged["error"]) == (400, _UNSUPPORTED)


@pytest.mark.parametrize(
    ("make_other", "stream"),
    [
        pytest.param(
            lambda: RecordingAdapter("beta", declares=("logprobs",)), False, id="undeclared"
        ),
        pytest.param(
            lambda: _NativeAdapter("beta"), True, id="declared-on-an-adapter-that-drops-it"
        ),
    ],
)
async def test_one_route_that_would_drop_logprob_token_ids_refuses_them(
    monkeypatch, make_other, stream
):
    """Its router may pick, or fail over to, any route, whatever the request carries."""
    alpha, other = RecordingAdapter("alpha"), make_other()
    app = _app(monkeypatch, [alpha, other])

    response = await _post(app, stream=stream, **_TOKEN_IDS)

    assert response.status_code == 400
    assert response.json()["error"]["message"] == _UNSUPPORTED
    assert alpha.calls == other.calls == []


@pytest.mark.parametrize("stream", [False, True])
async def test_logprob_token_ids_reach_routes_that_all_take_them(monkeypatch, stream):
    alpha, beta = RecordingAdapter("alpha"), RecordingAdapter("beta")
    app = _app(monkeypatch, [alpha, beta])

    response = await _post(app, stream=stream, **_TOKEN_IDS)

    assert response.status_code == 200, response.text
    [received] = alpha.calls + beta.calls
    assert received["logprob_token_ids"] == [32, 33]


async def test_a_lab_route_does_not_refuse_an_interactive_requests_token_ids(monkeypatch):
    """A lab route serves batch work only, so it never serves this request."""
    alpha = RecordingAdapter("alpha")
    lab = RecordingAdapter("lab", declares=(), route_metadata={"lab_machine": "lab-a"})
    app = _app(monkeypatch, [alpha, lab])

    response = await _post(app, **_TOKEN_IDS)

    assert response.status_code == 200, response.text
    assert alpha.calls[0]["logprob_token_ids"] == [32, 33]
    assert lab.calls == []


async def test_an_empty_logprob_token_ids_asks_for_nothing_and_is_served(monkeypatch):
    """Dropped, an empty list changes nothing, so a route that drops it may serve it."""
    alpha = RecordingAdapter("alpha", declares=())
    app = _app(monkeypatch, [alpha])

    response = await _post(app, logprobs=True, logprob_token_ids=[])

    assert response.status_code == 200, response.text
    assert len(alpha.calls) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_a_request_without_logprob_token_ids_is_served_by_a_route_without_them(
    monkeypatch, stream
):
    alpha = RecordingAdapter("alpha", declares=())
    app = _app(monkeypatch, [alpha])

    response = await _post(app, stream=stream, logprobs=True, top_logprobs=3)

    assert response.status_code == 200, response.text
    [received] = alpha.calls
    assert (received["logprobs"], received["top_logprobs"]) == (True, 3)
    assert "logprob_token_ids" not in received


# --- a malformed usage block -------------------------------------------------


# An upstream that answered has been paid for. A count that cannot be read is
# billed as 0 and logged (serving.utils.token_utils.usage_count); the request
# succeeds, and the body reports what was billed.
_MALFORMED_USAGE = [
    pytest.param(
        {"prompt_tokens": "lots", "completion_tokens": 3, "total_tokens": 4},
        {"prompt_tokens": 0, "completion_tokens": 3, "total_tokens": 4},
        id="text",
    ),
    pytest.param(
        {"prompt_tokens": 5, "completion_tokens": None, "total_tokens": "?"},
        {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
        id="null-and-text",
    ),
    pytest.param(
        {"prompt_tokens": -1, "completion_tokens": 2, "total_tokens": 1},
        {"prompt_tokens": 0, "completion_tokens": 2, "total_tokens": 1},
        id="negative",
    ),
    pytest.param(
        {"prompt_tokens": "12", "completion_tokens": 3.0, "total_tokens": "15"},
        {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15},
        id="numeric-strings",
    ),
    pytest.param(
        {"prompt_tokens": 5, "completion_tokens": 3, "prompt_tokens_details": "n/a"},
        {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        id="odd-details-and-no-total",
    ),
]


@pytest.mark.parametrize(("usage", "billed"), _MALFORMED_USAGE)
async def test_a_malformed_usage_block_is_billed_as_read_not_failed(monkeypatch, usage, billed):
    alpha = RecordingAdapter("alpha", usage=usage)
    app = _app(monkeypatch, [alpha])
    increments: list[dict[str, Any]] = []
    original = CostTracker.charge

    def _record(self, **kwargs):
        increments.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(CostTracker, "charge", _record)

    response = await _post(app)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["choices"][0]["message"]["content"] == "from alpha"
    assert {k: body["usage"][k] for k in billed} == billed
    assert "prompt_tokens_details" not in body["usage"] or isinstance(
        body["usage"]["prompt_tokens_details"], dict
    )
    [charged] = increments
    assert (charged["prompt_tokens"], charged["completion_tokens"]) == (
        billed["prompt_tokens"],
        billed["completion_tokens"],
    )


async def _charged(monkeypatch) -> list[dict[str, Any]]:
    increments: list[dict[str, Any]] = []
    original = CostTracker.charge

    def _record(self, **kwargs):
        increments.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(CostTracker, "charge", _record)
    return increments


def _stream_with_usage(usage: dict[str, Any]) -> list[Any]:
    usage_chunk = {
        "id": "chatcmpl-usage",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": _MODEL,
        "choices": [],
        "usage": usage,
    }
    return [
        RecordingAdapter("alpha").format_stream_chunk(model=_MODEL, content="streamed"),
        usage_chunk,
        done_sentinel(),
    ]


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 5, "completion_tokens": 3, "reasoning_tokens": 4},
        {"prompt_tokens": 5, "completion_tokens": 3, "reasoning_tokens": 4, "total_tokens": "?"},
    ],
    ids=["no-total", "unreadable-total"],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_reasoning_is_billed_the_same_without_a_reported_total(monkeypatch, usage, stream):
    """Without a reported total, reasoning counts on top of completion (3 + 4).

    A total the gateway fills in for the response model must never reach
    billing: equal to prompt + completion, it reads as "reasoning already
    included" and would charge 3.
    """
    script = _stream_with_usage(usage) if stream else None
    alpha = RecordingAdapter("alpha", usage=None if stream else usage, stream_script=script)
    app = _app(monkeypatch, [alpha])
    increments = await _charged(monkeypatch)

    response = await _post(app, stream=stream)

    assert response.status_code == 200, response.text
    [charged] = increments
    assert charged["total_tokens"] is None
    assert (
        billable_output_tokens(
            prompt_tokens=charged["prompt_tokens"],
            completion_tokens=charged["completion_tokens"],
            reasoning_tokens=charged["reasoning_tokens"],
            total_tokens=charged["total_tokens"],
        )
        == 7
    )
    if not stream:
        assert response.json()["usage"]["total_tokens"] == 8  # the client's copy, filled in


_CLIENT_USAGE_CASES = [
    pytest.param({"prompt_tokens": 5, "completion_tokens": 3}, id="no-total"),
    pytest.param({"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": "?"}, id="bad-total"),
    pytest.param({"prompt_tokens": 5, "completion_tokens": None}, id="null-completion"),
    pytest.param({"prompt_tokens": "lots", "completion_tokens": 3, "total_tokens": 4}, id="text"),
    pytest.param(
        {"prompt_tokens": 5, "completion_tokens": 3, "prompt_tokens_details": "n/a"},
        id="odd-details",
    ),
]


def _client_usages(response, path: str) -> list[dict[str, Any]]:
    if path == "stream":
        return [
            json.loads(line[6:])["usage"]
            for line in response.text.splitlines()
            if line.startswith("data: {") and '"usage"' in line
        ]
    return [json.loads(response.content)["usage"]]


@pytest.mark.parametrize("usage", _CLIENT_USAGE_CASES)
@pytest.mark.parametrize("path", ["non-stream", "stream", "buffered"])
async def test_every_path_hands_the_client_a_valid_openai_usage(monkeypatch, usage, path):
    """A strict client validates usage with the OpenAI SDK's own model.

    The internal billing copy keeps "not reported"; only what is sent is completed.
    """
    stream_script = None if path == "non-stream" else _stream_with_usage(usage)
    alpha = RecordingAdapter(
        "alpha", usage=usage if path == "non-stream" else None, stream_script=stream_script
    )
    app = _app(monkeypatch, [alpha], force_streaming=path == "buffered")

    response = await _post(app, stream=path == "stream")

    assert response.status_code == 200, response.text
    [sent] = _client_usages(response, path)
    CompletionUsage.model_validate(sent)
    assert isinstance(sent["total_tokens"], int)


@pytest.mark.parametrize(("usage", "_billed"), _MALFORMED_USAGE)
async def test_a_malformed_usage_chunk_does_not_break_a_stream(monkeypatch, usage, _billed):
    usage_chunk = {
        "id": "chatcmpl-usage",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": _MODEL,
        "choices": [],
        "usage": usage,
    }
    alpha = RecordingAdapter(
        "alpha",
        stream_script=[
            RecordingAdapter("alpha").format_stream_chunk(model=_MODEL, content="streamed"),
            usage_chunk,
            done_sentinel(),
        ],
    )
    app = _app(monkeypatch, [alpha])

    response = await _post(app, stream=True)

    assert response.status_code == 200, response.text
    assert '"streamed"' in response.text
    assert response.text.rstrip().endswith("data: [DONE]")


# --- buffered streaming: failures after the first byte -----------------------


@pytest.fixture
def quick_keepalive(monkeypatch):
    """Send the buffered-stream keepalive after 20ms instead of 15s."""
    monkeypatch.setattr(completions, "_FORCE_STREAMING_KEEPALIVE_S", 0.02)


def _error_body(response) -> dict[str, Any]:
    # Keepalive whitespace precedes the JSON; parsers ignore it, so may we.
    assert response.content[:1].isspace(), "a keepalive byte was expected first"
    return json.loads(response.content)


async def test_an_upstream_crash_after_a_keepalive_ends_in_an_error_body(
    monkeypatch, quick_keepalive
):
    """The 200 is committed by then; the body must say what happened, scrubbed."""
    adapter = RecordingAdapter(
        "alpha",
        stream_script=[0.2, RuntimeError("upstream exploded: secret-internal-detail")],
    )
    app = _app(monkeypatch, [adapter], force_streaming=True)

    response = await _post(app)

    assert response.status_code == 200
    body = _error_body(response)
    assert body["error"]["code"] == 500
    assert "secret-internal-detail" not in response.text


async def test_the_buffer_turns_a_late_exception_into_an_error_body(quick_keepalive):
    """Defence in depth, so called directly: ``StreamSession`` already turns
    failures into error events, and this is what is left if it ever does not.
    Once a keepalive byte has committed the 200, raising would cut the body off.
    """

    async def _late_failure():
        await asyncio.sleep(0.2)
        raise RuntimeError("stream state broke: secret-internal-detail")
        yield  # pragma: no cover - makes this an async generator

    body = b"".join(
        [
            part
            async for part in completions._streaming_response_with_keepalive(
                _late_failure(), request_id="req-late", model=_MODEL, request_headers={}
            )
        ]
    )

    assert body[:1].isspace()
    error = json.loads(body)["error"]
    assert error["code"] == 500
    assert "secret-internal-detail" not in body.decode()


async def test_the_buffer_raises_a_failure_before_any_byte(quick_keepalive):
    """Nothing committed yet: raising lets the route answer with a real status."""

    async def _early_failure():
        raise RuntimeError("no upstream")
        yield  # pragma: no cover - makes this an async generator

    with pytest.raises(RuntimeError, match="no upstream"):
        async for _ in completions._streaming_response_with_keepalive(
            _early_failure(), request_id="req-early", model=_MODEL, request_headers={}
        ):
            pass


async def test_an_upstream_error_event_after_a_keepalive_ends_in_an_error_body(
    monkeypatch, quick_keepalive
):
    error_event = {"error": {"message": "rate limited upstream", "code": 429}}
    adapter = RecordingAdapter("alpha", stream_script=[0.2, error_event])
    app = _app(monkeypatch, [adapter], force_streaming=True)

    response = await _post(app)

    assert response.status_code == 200
    body = _error_body(response)
    assert body["error"]["code"] == 429


async def test_a_slow_upstream_is_kept_alive_and_still_answers(monkeypatch, quick_keepalive):
    adapter = RecordingAdapter(
        "alpha",
        stream_script=[
            0.1,
            RecordingAdapter("alpha").format_stream_chunk(model=_MODEL, content="late "),
            0.1,
            RecordingAdapter("alpha").format_stream_chunk(model=_MODEL, content="answer"),
            done_sentinel(),
        ],
    )
    app = _app(monkeypatch, [adapter], force_streaming=True)

    response = await _post(app)

    assert response.status_code == 200
    assert response.content[:1].isspace()
    assert json.loads(response.content)["choices"][0]["message"]["content"] == "late answer"


async def test_upstream_chatter_does_not_hold_back_the_keepalive(monkeypatch):
    """SSE comments and buffered chunks re-arm the queue's timer without sending
    the client a byte, so the buffer counts from the last byte the client got:
    a full interval since then earns a keepalive even while chunks keep coming.
    """

    class _Clock:
        now = 1000.0

        def monotonic(self) -> float:
            return self.now

        def time(self) -> float:
            return time.time()

    clock = _Clock()
    monkeypatch.setattr(completions, "time", clock)

    async def _chatty():
        # Every item is ready at once, so the queue never times out; only the
        # clock says the client has waited a full interval.
        clock.now += completions._FORCE_STREAMING_KEEPALIVE_S
        yield ": keepalive\n\n"
        yield RecordingAdapter("alpha").format_stream_chunk(model=_MODEL, content="answer")
        yield done_sentinel()

    parts = [
        part
        async for part in completions._streaming_response_with_keepalive(
            _chatty(), request_id="req-chatty", model=_MODEL, request_headers={}
        )
    ]

    assert parts.count(b" ") == 1
    assert parts[0] == b" "
    assert json.loads(b"".join(parts))["choices"][0]["message"]["content"] == "answer"
