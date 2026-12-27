"""Regression tests verifying single JSON decode/encode across streaming paths.

Ensures that an upstream OpenAI SSE stream undergoes at most one ``json.loads``
(at adapter ingress) and one ``json.dumps`` per emitted wire frame (at the HTTP
egress boundary) across:

- ``/v1/chat/completions`` SSE through ``FixedRouter``, ``RouteWiseRouter``,
  ``HybridRouter``, and ``NimbusRouter``;
- forced-stream buffered non-streaming responses (``_streaming_response_with_keepalive``);
- ``/v1/messages`` on OpenAI-backed models (``_RoutedMessagesDispatcher.stream_messages``);
- ``/v1/responses`` streaming (``_response_events`` + ``ResponsesStreamTranslator``).
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from routing.backends import LocalBackend, RouteWiseCloudBackend
from routing.decisions import RoutingDecision
from routing.hybrid import HybridRouter
from routing.hybrid_stream_frames import is_client_visible
from routing.nimbus import NimbusRouter
from routing.routers import FixedRouter
from routing.routewise.config import RouteWiseConfig
from routing.routewise.router import RouteWiseRouter
from routing.strategies import build_router
from routing.streaming import has_non_empty_content
from serving.adapters import openai_compat
from serving.adapters.base import BaseAdapter, ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.adapters.upstream_limiter import EngineDeclined
from serving.servers.routers import (
    anthropic_messages,
    completions,
    responses,
)
from serving.servers.routers.completions import (
    ChatStream,
    _streaming_response_with_keepalive,
)
from serving.servers.routers.completions_cost import CostTracker, PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.completions_stream import StreamSession
from serving.servers.routers.routing_info import RoutingInfo

MODEL = "bench-model"
MESSAGES = [{"role": "user", "content": "hello"}]


def _upstream_sse_frames(n_content: int, *, include_reasoning: bool = False) -> list[str]:
    frames = [
        f"data: {json.dumps({'id': 'up-1', 'object': 'chat.completion.chunk', 'created': 100, 'model': MODEL, 'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]})}"
    ]
    if include_reasoning:
        frames.append(
            f"data: {json.dumps({'id': 'up-1', 'object': 'chat.completion.chunk', 'created': 100, 'model': MODEL, 'choices': [{'index': 0, 'delta': {'reasoning_content': 'think'}, 'finish_reason': None}]})}"
        )
    for idx in range(n_content):
        frames.append(
            f"data: {json.dumps({'id': 'up-1', 'object': 'chat.completion.chunk', 'created': 100, 'model': MODEL, 'choices': [{'index': 0, 'delta': {'content': f'tok{idx}'}, 'finish_reason': None}]})}"
        )
    frames.append(
        f"data: {json.dumps({'id': 'up-1', 'object': 'chat.completion.chunk', 'created': 100, 'model': MODEL, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': n_content, 'total_tokens': 10 + n_content}})}"
    )
    frames.append("data: [DONE]")
    return frames


def _make_openai_adapter(
    frames: list[str],
    *,
    provider: str = "local-vllm",
    endpoint_id: str = f"{MODEL}:local-12003",
    base_url: str = "http://127.0.0.1:12003/v1",
    deployment_type: str = "auto",
) -> OpenAICompatAdapter:
    cfg = ModelConfig(
        id=MODEL,
        name=MODEL,
        provider=provider,
        base_url=base_url,
        endpoint_id=endpoint_id,
        deployment_type=deployment_type,
        processor="default",
        pricing={"prompt": "0.001", "completion": "0.002"},
    )
    adapter = OpenAICompatAdapter(cfg)

    async def fake_stream_post(*_args: Any, **_kwargs: Any):
        for frame in frames:
            yield frame

    adapter.http = MagicMock(stream_post=fake_stream_post)
    return adapter


def _make_session(active_router: Any, *, headers: dict[str, str] | None = None) -> StreamSession:
    cl_logger = MagicMock(spec=CompletionsLogger)
    cl_logger.build_db_params.return_value = {"stream": True}
    pricing_lookup = MagicMock(spec=PricingLookup)
    pricing_lookup.raw_dict_for_routing.return_value = {"prompt": "0.001", "completion": "0.002"}
    cost_tracker = MagicMock(spec=CostTracker)
    cost_tracker.quote.return_value = None
    cost_tracker.charge.side_effect = lambda **kw: kw["routing"]
    cost_tracker.schedule_increment = AsyncMock(side_effect=lambda **kw: kw["routing"])
    return StreamSession(
        routing=RoutingInfo(request_id="req-1", model=MODEL, provider="router"),
        model=MODEL,
        messages=MESSAGES,
        params={"stream": True},
        request_id="req-1",
        start_time=100.0,
        request_headers=headers or {},
        metadata={},
        user_id="user-1",
        is_synthetic_probe=False,
        suppress_synthetic_logging=False,
        log_store=MagicMock(),
        active_router=active_router,
        cost_tracker=cost_tracker,
        completions_logger=cl_logger,
        pricing_lookup=pricing_lookup,
        get_adapter_config_for_provider=lambda _p, _b: None,
    )


@dataclass
class _ForceLocalPolicy:
    def select_backend(
        self, model_id: str, messages: Any, *, routing_options: Any = None, **_: Any
    ):
        return RoutingDecision(backend="local", target=None)

    def fallback_backends(
        self, model_id: str, messages: Any, decision: Any, *, routing_options: Any = None, **_: Any
    ):
        return ()


class _DecliningNimbusLocal(BaseAdapter):
    """Minimal local Nimbus adapter that declines admission so cloud streams."""

    def __init__(self) -> None:
        super().__init__(
            ModelConfig(
                id=MODEL,
                name=MODEL,
                provider="local-nimbus",
                base_url="http://localhost:18000/v1",
                endpoint_id=f"{MODEL}:local-18000",
                context_length=8192,
                admission="nimbus",
                deployment_type="self_hosted",
                admission_lease_socket="/run/nimbus/18000.sock",
            )
        )

    async def chat_completion(
        self, messages: list[dict[str, Any]], **params: Any
    ) -> dict[str, Any]:
        del messages, params
        raise EngineDeclined("declined_at_cutoff", ttft_left_ms=420.0, engine_request_id="r1")

    async def stream_chat_completion(self, messages: list[dict[str, Any]], **params: Any):
        del messages, params
        raise EngineDeclined("declined_at_cutoff", ttft_left_ms=420.0, engine_request_id="r1")
        yield {}  # pragma: no cover - keeps async generator type


async def _build_router(kind: str, adapter: OpenAICompatAdapter) -> Any:
    fixed = FixedRouter()
    if kind == "fixed":
        fixed.register_route(MODEL, [(adapter, 1.0)])
        return fixed
    if kind == "routewise":
        fixed.register_route(MODEL, [(adapter, 1.0)])
        return RouteWiseRouter(
            route_table=fixed,
            config=RouteWiseConfig(budget_alpha=0.0, fallback_mode="policy", random_seed=0),
        )
    if kind == "hybrid":
        cloud_adapter = _make_openai_adapter(
            [],
            provider="cloud-openai",
            endpoint_id=f"{MODEL}:cloud-api",
            base_url="https://cloud.example/v1",
            deployment_type="provider_api",
        )
        fixed.register_route(MODEL, [(adapter, 1.0), (cloud_adapter, 1.0)])
        local = LocalBackend(
            fixed, endpoint_scope={adapter.config.endpoint_id}, model_scope={MODEL}
        )
        cloud_rw = RouteWiseRouter(
            config=RouteWiseConfig(budget_alpha=0.0, fallback_mode="policy", random_seed=0)
        )
        cloud = RouteWiseCloudBackend(
            cloud_rw,
            table=fixed,
            endpoint_scope={cloud_adapter.config.endpoint_id},
            model_scope={MODEL},
        )
        return HybridRouter(policy=_ForceLocalPolicy(), local=local, cloud=cloud)
    if kind == "nimbus":
        local_stub = _DecliningNimbusLocal()
        cloud_adapter = _make_openai_adapter(
            [],
            provider="cloud-openai",
            endpoint_id=f"{MODEL}:cloud-api",
            base_url="https://cloud.example/v1",
            deployment_type="provider_api",
        )
        cloud_adapter.http = adapter.http
        fixed.register_route(MODEL, [(local_stub, 1.0), (cloud_adapter, 1.0)])
        nimbus = build_router(
            "nimbus",
            {"cloud_ttft": {"fixed_ms": 400.0, "per_input_token_ms": 0.1}},
        )
        assert isinstance(nimbus, NimbusRouter)
        nimbus.attach_route_table(fixed, model_scope={MODEL})
        await nimbus.start()
        return nimbus
    raise AssertionError(f"unknown router kind: {kind}")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("router_kind", ["fixed", "routewise", "hybrid", "nimbus"])
async def test_chat_completions_sse_parses_and_serializes_once_per_frame(
    monkeypatch: pytest.MonkeyPatch,
    router_kind: str,
) -> None:
    n_content = 20
    upstream_frames = _upstream_sse_frames(n_content)
    # Role + n_content + terminal usage frame (excludes [DONE]).
    expected_loads = 1 + n_content + 1
    # Initial role chunk + n_content chunks + final usage chunk.
    expected_dumps = 1 + n_content + 1

    adapter = _make_openai_adapter(upstream_frames)
    router = await _build_router(router_kind, adapter)
    session = _make_session(router)
    chat_stream = ChatStream(
        session=session,
        adapter_chunks=router.stream_chat_completion(MODEL, MESSAGES, request_id="req-1"),
        buffered=False,
        request_id="req-1",
        model=MODEL,
        request_headers={},
        provider_header=None,
    )

    counts = {"loads": 0, "dumps": 0}
    real_loads = json.loads
    real_dumps = json.dumps

    real_sse_decode = openai_compat.decode_sse_json

    def counting_loads(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_loads(*args, **kwargs)

    def counting_sse_decode(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_sse_decode(*args, **kwargs)

    def counting_dumps(*args: Any, **kwargs: Any) -> str:
        caller = inspect.currentframe()
        caller_file = caller.f_back.f_code.co_filename if caller and caller.f_back else ""
        if not caller_file.endswith("serving/utils/logging.py"):
            counts["dumps"] += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)
    monkeypatch.setattr(openai_compat, "decode_sse_json", counting_sse_decode)
    monkeypatch.setattr(json, "dumps", counting_dumps)

    await chat_stream.prime()
    wire_frames = [frame async for frame in chat_stream.frames()]

    assert counts["loads"] == expected_loads
    assert counts["dumps"] == expected_dumps

    # External wire contract verification: SSE format, uniform completion id,
    # no leaked _routing, full content, and trailing [DONE].
    assert wire_frames[-1] == "data: [DONE]\n\n"
    parsed = [real_loads(f[6:]) for f in wire_frames[:-1]]
    assert len(parsed) == expected_dumps
    assert parsed[0]["choices"][0]["delta"] == {"role": "assistant"}
    ids = {p["id"] for p in parsed}
    assert len(ids) == 1
    assert all("_routing" not in p for p in parsed)
    text = "".join(p["choices"][0]["delta"].get("content", "") for p in parsed)
    assert text == "".join(f"tok{i}" for i in range(n_content))
    assert parsed[-1]["usage"]["completion_tokens"] == n_content


@pytest.mark.unit
@pytest.mark.asyncio
async def test_buffered_stream_does_zero_per_frame_json_dumps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    n_content = 15
    upstream_frames = _upstream_sse_frames(n_content)
    adapter = _make_openai_adapter(upstream_frames)
    router = await _build_router("fixed", adapter)
    session = _make_session(router)
    chat_stream = ChatStream(
        session=session,
        adapter_chunks=router.stream_chat_completion(MODEL, MESSAGES, request_id="req-1"),
        buffered=True,
        request_id="req-1",
        model=MODEL,
        request_headers={},
        provider_header=None,
    )

    counts = {"loads": 0, "dumps": 0}
    real_loads = json.loads
    real_dumps = json.dumps

    real_sse_decode = openai_compat.decode_sse_json

    def counting_loads(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_loads(*args, **kwargs)

    def counting_sse_decode(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_sse_decode(*args, **kwargs)

    def counting_dumps(*args: Any, **kwargs: Any) -> str:
        caller = inspect.currentframe()
        caller_file = caller.f_back.f_code.co_filename if caller and caller.f_back else ""
        if not caller_file.endswith("serving/utils/logging.py"):
            counts["dumps"] += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)
    monkeypatch.setattr(openai_compat, "decode_sse_json", counting_sse_decode)
    monkeypatch.setattr(json, "dumps", counting_dumps)

    body_parts = [
        part
        async for part in _streaming_response_with_keepalive(
            chat_stream.session_stream(),
            request_id="req-1",
            model=MODEL,
            request_headers={},
        )
    ]

    # Single decode per upstream frame, single json.dumps for the whole buffered response.
    assert counts["loads"] == 1 + n_content + 1
    assert counts["dumps"] == 1

    body = real_loads(b"".join(body_parts).decode("utf-8"))
    assert body["choices"][0]["message"]["content"] == "".join(f"tok{i}" for i in range(n_content))
    assert body["usage"]["completion_tokens"] == n_content


@pytest.mark.unit
@pytest.mark.asyncio
async def test_responses_stream_eliminates_intermediate_chat_json_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    n_content = 12
    upstream_frames = _upstream_sse_frames(n_content)
    adapter = _make_openai_adapter(upstream_frames)
    router = await _build_router("fixed", adapter)
    session = _make_session(router)
    chat_stream = ChatStream(
        session=session,
        adapter_chunks=router.stream_chat_completion(MODEL, MESSAGES, request_id="req-1"),
        buffered=False,
        request_id="req-1",
        model=MODEL,
        request_headers={},
        provider_header=None,
    )

    counts = {"loads": 0, "chat_format_calls": 0}
    real_loads = json.loads
    real_format_sse_frame = completions.format_sse_frame

    real_sse_decode = openai_compat.decode_sse_json

    def counting_loads(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_loads(*args, **kwargs)

    def counting_sse_decode(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_sse_decode(*args, **kwargs)

    def counting_format_sse_frame(*args: Any, **kwargs: Any) -> str:
        counts["chat_format_calls"] += 1
        return real_format_sse_frame(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)
    monkeypatch.setattr(openai_compat, "decode_sse_json", counting_sse_decode)
    monkeypatch.setattr(completions, "format_sse_frame", counting_format_sse_frame)

    await chat_stream.prime()
    events = [
        ev.decode("utf-8")
        async for ev in responses._response_events(
            chat_stream.chunks(),
            response_store=None,
            body={"model": MODEL},
            model=MODEL,
            response_id="resp_single_json",
            created_at=100,
            previous_response_id=None,
            store=False,
            convo_messages=[],
            user_id="user-1",
        )
    ]

    assert counts["loads"] == 1 + n_content + 1
    assert counts["chat_format_calls"] == 0
    joined = "".join(events)
    assert "event: response.completed" in joined
    assert f'"text": "{"".join(f"tok{i}" for i in range(n_content))}"' in joined


@pytest.mark.unit
@pytest.mark.asyncio
async def test_messages_on_openai_backend_parses_upstream_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    n_content = 12
    upstream_frames = _upstream_sse_frames(n_content, include_reasoning=True)
    adapter = _make_openai_adapter(upstream_frames)
    router = await _build_router("routewise", adapter)

    router_adapter = anthropic_messages._RoutedMessagesDispatcher(
        router=router,
        canonical=MODEL,
        representative_adapter=adapter,
        modalities=frozenset({"text"}),
    )

    counts = {"loads": 0}
    real_loads = json.loads

    real_sse_decode = openai_compat.decode_sse_json

    def counting_loads(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_loads(*args, **kwargs)

    def counting_sse_decode(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_sse_decode(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)
    monkeypatch.setattr(openai_compat, "decode_sse_json", counting_sse_decode)

    usage_sink: dict[str, Any] = {}
    out = b"".join(
        [
            chunk
            async for chunk in router_adapter.stream_messages(
                {
                    "model": MODEL,
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
                request_id="req-msg-1",
                usage_sink=usage_sink,
            )
        ]
    )

    # Role + reasoning + n_content + final usage frame; zero second decode in translator.
    assert counts["loads"] == 1 + 1 + n_content + 1
    text = out.decode("utf-8")
    assert "event: message_start" in text
    assert '"thinking": "think"' in text
    assert '"text": "tok0"' in text
    assert "event: message_stop" in text
    assert usage_sink["output_tokens"] == n_content
    assert usage_sink["_routing"]["provider"] == "local-vllm"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_strict_openai_mode_strips_reasoning_on_structured_chunks() -> None:
    upstream_frames = _upstream_sse_frames(2, include_reasoning=True)
    adapter = _make_openai_adapter(upstream_frames)
    router = await _build_router("fixed", adapter)
    headers = {"x-reasoning-passthrough": "false"}
    session = _make_session(router, headers=headers)
    chat_stream = ChatStream(
        session=session,
        adapter_chunks=router.stream_chat_completion(MODEL, MESSAGES, request_id="req-strict"),
        buffered=False,
        request_id="req-strict",
        model=MODEL,
        request_headers=headers,
        provider_header=None,
    )

    await chat_stream.prime()
    wire_frames = [frame async for frame in chat_stream.frames()]
    parsed = [json.loads(f[6:]) for f in wire_frames if f != "data: [DONE]\n\n"]
    # Reasoning chunk dropped on the wire, content chunks preserved.
    assert all(
        "reasoning_content" not in (p["choices"][0]["delta"] if p.get("choices") else {})
        for p in parsed
    )
    text = "".join(p["choices"][0]["delta"].get("content", "") for p in parsed if p.get("choices"))
    assert text == "tok0tok1"
    # Reasoning still preserved in DB log payload.
    log_payload = session._completions_logger.schedule_log.call_args.args[1]
    assert log_payload["response"]["choices"][0]["message"]["reasoning_content"] == "think"


def _literal_done_upstream_sse_frames() -> tuple[list[str], str]:
    tokens = ["[DONE]", "data: [DONE]\n\n", " after literal [DONE]"]
    frames = [
        f"data: {json.dumps({'id': 'up-done', 'object': 'chat.completion.chunk', 'created': 100, 'model': MODEL, 'choices': [{'index': 0, 'delta': {'role': 'assistant'}, 'finish_reason': None}]})}"
    ]
    for tok in tokens:
        frames.append(
            f"data: {json.dumps({'id': 'up-done', 'object': 'chat.completion.chunk', 'created': 100, 'model': MODEL, 'choices': [{'index': 0, 'delta': {'content': tok}, 'finish_reason': None}]})}"
        )
    frames.append(
        f"data: {json.dumps({'id': 'up-done', 'object': 'chat.completion.chunk', 'created': 100, 'model': MODEL, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': len(tokens), 'total_tokens': 10 + len(tokens)}})}"
    )
    frames.append("data: [DONE]")
    return frames, "".join(tokens)


@pytest.mark.unit
def test_literal_done_content_chunk_is_content_not_sentinel() -> None:
    literal_chunk = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": "[DONE]"}, "finish_reason": None}],
    }
    literal_sse_line_chunk = {
        "id": "c2",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"content": "data: [DONE]\n\n"}, "finish_reason": None}],
    }

    assert has_non_empty_content(literal_chunk) is True
    assert has_non_empty_content(literal_sse_line_chunk) is True
    assert is_client_visible(literal_chunk) is True
    assert is_client_visible(literal_sse_line_chunk) is True
    assert has_non_empty_content("data: [DONE]\n\n") is False


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("router_kind", ["fixed", "routewise", "hybrid", "nimbus"])
async def test_literal_done_in_content_streams_intact_across_routers(router_kind: str) -> None:
    upstream_frames, expected_text = _literal_done_upstream_sse_frames()
    adapter = _make_openai_adapter(upstream_frames)
    router = await _build_router(router_kind, adapter)
    session = _make_session(router)
    chat_stream = ChatStream(
        session=session,
        adapter_chunks=router.stream_chat_completion(MODEL, MESSAGES, request_id="req-done"),
        buffered=False,
        request_id="req-done",
        model=MODEL,
        request_headers={},
        provider_header=None,
    )

    await chat_stream.prime()
    wire_frames = [frame async for frame in chat_stream.frames()]

    assert wire_frames[-1] == "data: [DONE]\n\n"
    assert wire_frames.count("data: [DONE]\n\n") == 1
    parsed = [json.loads(f[6:]) for f in wire_frames[:-1] if f.startswith("data: ")]
    text = "".join(p["choices"][0]["delta"].get("content", "") for p in parsed if p.get("choices"))
    assert text == expected_text
    assert any(p["choices"][0].get("finish_reason") == "stop" for p in parsed if p.get("choices"))
    log_payload = session._completions_logger.schedule_log.call_args.args[1]
    assert log_payload["response"]["choices"][0]["message"]["content"] == expected_text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_literal_done_in_content_survives_buffered_responses_and_messages() -> None:
    upstream_frames, expected_text = _literal_done_upstream_sse_frames()

    # 1. Buffered non-streaming path.
    buffered_adapter = _make_openai_adapter(upstream_frames)
    buffered_router = await _build_router("fixed", buffered_adapter)
    raw = b"".join(
        [
            part
            async for part in _streaming_response_with_keepalive(
                buffered_router.stream_chat_completion(MODEL, MESSAGES, request_id="req-buf-done"),
                request_id="req-buf-done",
                model=MODEL,
                request_headers={},
            )
        ]
    )
    buffered_body = json.loads(raw)
    assert buffered_body["choices"][0]["message"]["content"] == expected_text
    assert buffered_body["choices"][0]["finish_reason"] == "stop"

    # 2. /v1/responses translation path.
    resp_adapter = _make_openai_adapter(upstream_frames)
    resp_router = await _build_router("fixed", resp_adapter)
    resp_session = _make_session(resp_router)
    chat_stream = ChatStream(
        session=resp_session,
        adapter_chunks=resp_router.stream_chat_completion(
            MODEL, MESSAGES, request_id="req-resp-done"
        ),
        buffered=False,
        request_id="req-resp-done",
        model=MODEL,
        request_headers={},
        provider_header=None,
    )
    await chat_stream.prime()
    resp_events = [
        ev.decode("utf-8")
        async for ev in responses._response_events(
            chat_stream.chunks(),
            response_store=None,
            body={"model": MODEL},
            model=MODEL,
            response_id="resp_literal_done",
            created_at=100,
            previous_response_id=None,
            store=False,
            convo_messages=[],
            user_id="user-1",
        )
    ]
    joined_resp = "".join(resp_events)
    assert "event: response.completed" in joined_resp
    assert json.dumps(expected_text) in joined_resp

    # 3. /v1/messages translation path.
    msg_adapter = _make_openai_adapter(upstream_frames)
    msg_router = await _build_router("routewise", msg_adapter)
    dispatcher = anthropic_messages._RoutedMessagesDispatcher(
        router=msg_router,
        canonical=MODEL,
        representative_adapter=msg_adapter,
        modalities=frozenset({"text"}),
    )
    usage_sink: dict[str, Any] = {}
    msg_out = b"".join(
        [
            chunk
            async for chunk in dispatcher.stream_messages(
                {
                    "model": MODEL,
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
                request_id="req-msg-done",
                usage_sink=usage_sink,
            )
        ]
    ).decode("utf-8")
    assert "event: message_stop" in msg_out
    deltas: list[str] = []
    for block in msg_out.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                if ev.get("type") == "content_block_delta":
                    deltas.append(ev["delta"].get("text", ""))
    assert "".join(deltas) == expected_text


@pytest.mark.unit
@pytest.mark.asyncio
async def test_chat_stream_wire_frames_and_prepared_messages_single_decode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ChatStream.wire_frames`` and ``_RoutedMessagesDispatcher(_prepared_events=True)`` stay single-decode."""
    from serving.stream import PreparedSSEEvent

    n_content = 12
    upstream_frames = _upstream_sse_frames(n_content, include_reasoning=True)

    counts = {"loads": 0}
    real_loads = json.loads
    real_sse_decode = openai_compat.decode_sse_json

    def counting_loads(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_loads(*args, **kwargs)

    def counting_sse_decode(*args: Any, **kwargs: Any) -> Any:
        counts["loads"] += 1
        return real_sse_decode(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)
    monkeypatch.setattr(openai_compat, "decode_sse_json", counting_sse_decode)

    # 1. ChatStream.wire_frames() produces compact UTF-8 SSE bytes with single upstream decode.
    chat_adapter = _make_openai_adapter(upstream_frames)
    chat_router = await _build_router("fixed", chat_adapter)
    chat_session = _make_session(chat_router)
    chat_stream = ChatStream(
        session=chat_session,
        adapter_chunks=chat_router.stream_chat_completion(
            MODEL, MESSAGES, request_id="req-wire-chat"
        ),
        buffered=False,
        request_id="req-wire-chat",
        model=MODEL,
        request_headers={},
        provider_header=None,
    )
    await chat_stream.prime()
    wire_chunks = [c async for c in chat_stream.wire_frames()]
    assert all(isinstance(c, bytes) for c in wire_chunks)
    assert counts["loads"] == 1 + 1 + n_content + 1
    chat_wire = b"".join(wire_chunks).decode("utf-8")
    assert "data: [DONE]\n\n" in chat_wire
    assert f'"content": "tok{n_content - 1}"' in chat_wire

    # 2. _RoutedMessagesDispatcher(_prepared_events=True) emits PreparedSSEEvent with single decode.
    counts["loads"] = 0
    msg_adapter = _make_openai_adapter(upstream_frames)
    msg_router = await _build_router("routewise", msg_adapter)
    dispatcher = anthropic_messages._RoutedMessagesDispatcher(
        router=msg_router,
        canonical=MODEL,
        representative_adapter=msg_adapter,
        modalities=frozenset({"text"}),
    )
    usage_sink: dict[str, Any] = {}
    events = [
        ev
        async for ev in dispatcher.stream_messages(
            {
                "model": MODEL,
                "max_tokens": 64,
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
            request_id="req-msg-prep",
            usage_sink=usage_sink,
            _prepared_events=True,
        )
    ]
    assert counts["loads"] == 1 + 1 + n_content + 1
    assert all(isinstance(ev, PreparedSSEEvent) for ev in events)
    assert any(ev.event_type == "message_stop" for ev in events)
    assert usage_sink["output_tokens"] == n_content
    assert usage_sink["_routing"]["provider"] == "local-vllm"
