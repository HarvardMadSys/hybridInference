"""A real LeaseClient talking to a scripted Nimbus peer and a stub SGLang stream."""

from __future__ import annotations

import asyncio
import json
import math
import time
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from llm_nimbus.server import leases

from routing.routers import FixedRouter
from routing.strategies import build_router
from serving.adapters import nimbus_lease
from serving.adapters.base import ModelConfig
from serving.adapters.engine_admission import AdmissionTerms, admission_context
from serving.adapters.nimbus_lease import close_nimbus_lease_clients
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.http import AsyncHTTPClient
from serving.utils import context as req_ctx

ASK = [{"role": "user", "content": "hi"}]


@asynccontextmanager
async def _engine(reply=None, *, hold=None, drop_first=False, **config):
    """Record frames through EOF so tests can check settlement without sleeps."""
    events = []

    async def peer(reader, writer):
        writer.write(leases.encode(leases.Hello(engine="sglang")))
        try:
            while True:
                event = leases.EVENTS.decode(await leases.read_payload(reader))
                events.append(event)
                if isinstance(event, leases.Acquire):
                    if hold is not None:
                        hold.set()
                        continue
                    if drop_first and len(events) == 1:
                        writer.close()
                        await writer.wait_closed()
                        return
                    grant = leases.Admitted(
                        event.seq, "lease", "r1", "admitted", 12, 4, 500, {"rid": "r1-abc"}
                    )
                    writer.write(leases.encode(reply or grant))
        except asyncio.IncompleteReadError:
            writer.close()
            await writer.wait_closed()

    # The pytest temporary path can exceed the platform's Unix socket limit.
    with TemporaryDirectory(dir="/tmp") as folder:
        path = f"{folder}/nimbus.sock"
        async with await asyncio.start_unix_server(peer, path):
            adapter = OpenAICompatAdapter(
                ModelConfig(
                    id="m",
                    name="m",
                    base_url="http://localhost:30000/v1",
                    provider="sglang",
                    deployment_type="self_hosted",
                    admission="nimbus",
                    admission_lease_socket=path,
                    endpoint_id="m:engine",
                    supports_tools=True,
                    **config,
                )
            )
            try:
                yield adapter, events
            finally:
                await close_nimbus_lease_clients()


def _frame(delta, total=None, finish=None):
    data = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if total is not None:
        data["usage"] = {
            "completion_tokens": total,
            "prompt_tokens": 12,
            "prompt_tokens_details": {"cached_tokens": 4},
        }
    return "data: " + json.dumps(data)


async def test_cancel_during_admission_withdraws_request_without_an_engine_post():
    pending = asyncio.Event()
    async with _engine(hold=pending) as (engine, events):
        engine.http = MagicMock()
        async with asyncio.timeout(3):
            task = asyncio.create_task(engine.chat_completion(ASK))
            await pending.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        engine.http.stream_post.assert_not_called()
    request, cancel = events
    assert isinstance(cancel, leases.CancelAcquire) and cancel.seq == request.seq


async def test_first_byte_timeout_cancels_a_pending_lease(monkeypatch):
    monkeypatch.setenv("STREAM_FIRST_BYTE_TIMEOUT_SECONDS", "0.1")
    pending = asyncio.Event()
    async with _engine(hold=pending) as (engine, events):
        engine.http = MagicMock()
        async with asyncio.timeout(3):
            with pytest.raises(TimeoutError):
                await engine.chat_completion(ASK)
        assert pending.is_set()
        engine.http.stream_post.assert_not_called()
    request, cancel = events
    assert isinstance(cancel, leases.CancelAcquire) and cancel.seq == request.seq


async def test_lost_peer_does_not_replay_acquire_and_next_request_reconnects(monkeypatch):
    async def generate(**kwargs):
        assert kwargs["json"]["response_format"] == {"type": "json_object"}
        yield _frame({"content": "{}"}, 1, "stop")
        yield "data: [DONE]"

    async with _engine(
        drop_first=True, admission_json_formats=True, supports_structured_output=True
    ) as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        with pytest.raises(aiohttp.ClientConnectionError):
            await engine.chat_completion(ASK)
        path = engine.config.admission_lease_socket
        with monkeypatch.context() as patch:
            patch.setattr(
                leases.LeaseClient, "connect", AsyncMock(side_effect=ConnectionRefusedError)
            )
            with pytest.raises(aiohttp.ClientConnectionError):
                await engine.chat_completion(ASK)
            assert path not in nimbus_lease._clients
        assert len(events) == 1
        result = await engine.chat_completion(ASK, response_format={"type": "json_object"})
    assert result["choices"][0]["message"]["content"] == "{}"
    assert [e.seq for e in events if isinstance(e, leases.Acquire)] == [1, 1]
    assert isinstance(events[-1], leases.Complete)


async def test_lease_reports_raw_tokens_but_only_relays_final_usage():
    sent = []

    async def generate(**kwargs):
        sent.append(kwargs)
        yield _frame({"role": "assistant"}, 0)
        yield _frame({"reasoning_content": "think"}, 3)
        yield _frame({"content": "yes"}, 5)
        yield _frame({}, 6, "stop")
        yield "data: [DONE]"

    terms = AdmissionTerms(404, "session", "request", 40, 400, 0.1)
    overrides = {"n": 4, "best_of": 3, "input_ids": [42], "prompt": "other", "input_embeds": []}
    async with _engine(
        extra_body={**overrides, "rid": "stale", "top_p": 0.7, "max_completion_tokens": 100},
        supported_params=["min_p", "logprobs", "top_logprobs"],
    ) as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        with req_ctx.push(
            **admission_context(terms), **{req_ctx.REQUEST_RECEIVED: time.monotonic() - 1}
        ):
            chunks = [
                s
                async for s in engine.stream_chat_completion(
                    ASK, max_tokens=9, min_p=0.05, logprobs=True, top_logprobs=2, top_k=12
                )
            ]
    [request] = sent
    assert request["url"] == "http://localhost:30000/v1/chat/completions"
    assert request["headers"]["X-Session-Id"] == "session"
    assert not any(key.lower().startswith("x-nimbus-") for key in request["headers"])
    body = request["json"]
    assert body["rid"] == "r1-abc"
    assert not overrides.keys() & body.keys()
    assert "max_completion_tokens" not in body and "top_k" not in body
    assert (body["min_p"], body["logprobs"], body["top_logprobs"]) == (0.05, True, 2)
    assert body["top_p"] == 0.7
    assert body["stream_options"] == {"include_usage": True, "continuous_usage_stats": True}
    acquire, sent_frame, first, *_, end = events
    assert isinstance(acquire, leases.Acquire)
    assert acquire.messages == body["messages"] == ASK
    assert acquire.max_tokens == body["max_tokens"] == 9
    assert (acquire.session_id, acquire.caller_request_id) == ("session", "request")
    assert acquire.elapsed_ms >= 1000
    assert (
        acquire.remote_ttft_ms,
        acquire.remote_ttft_fixed_ms,
        acquire.remote_ttft_per_token_ms,
    ) == (404, 400, 0.1)
    assert isinstance(sent_frame, leases.Sent)
    assert isinstance(first, leases.FirstToken) and first.total_tokens == 3
    assert isinstance(end, leases.Complete)
    assert (end.output_tokens, end.cached_tokens_reported) == (6, 4)
    # The SDK can fold unsent progress into Complete. A cumulative usage count
    # passed as a delta would report 3 + 5 + 6 here, even with the right final usage.
    progress = [n for e in events if isinstance(e, leases.Progress) for _, n in e.items]
    assert max([end.dirty_tokens, *progress]) == 6
    assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"
    payloads = [s for s in chunks[:-1] if isinstance(s, dict)]
    assert len(payloads) == len(chunks) - 1
    assert [p["usage"]["completion_tokens"] for p in payloads if p.get("usage")] == [6]
    assert payloads[0]["choices"][0]["delta"]["reasoning_content"] == "think"


@pytest.mark.parametrize("reports_cache", [False, True])
async def test_null_cache_details_match_nimbus_without_changing_gateway_accounting(reports_cache):
    async def generate(**kwargs):
        yield _frame({"content": "yes"}, 2, "stop")
        yield 'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":2,"prompt_tokens_details":null}}'
        yield "data: [DONE]"

    async with _engine(null_cache_details_means_miss=reports_cache) as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        result = await engine.chat_completion(ASK)
    assert events[-1].cached_tokens_reported == 0
    assert result["usage"]["total_tokens"] == 14
    assert result["usage"].get("cache_read_tokens") == (0 if reports_cache else None)


@pytest.mark.parametrize("bad", [True, -1, 1.5, 2**64])
async def test_invalid_usage_cannot_break_progress_or_settlement(bad):
    async def generate(**kwargs):
        yield _frame({"content": "yes"}, 3)
        yield 'data: {"choices":[],"usage":{"prompt_tokens":19,"completion_tokens":3}}'
        yield 'data: {"choices":[],"usage":["invalid"]}'
        usage = {"completion_tokens": bad, "prompt_tokens_details": {"cached_tokens": bad}}
        yield "data: " + json.dumps({"choices": [], "usage": usage})
        yield "data: [DONE]"

    async with _engine() as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        result = await engine.chat_completion(ASK)
    assert result["choices"][0]["message"]["content"] == "yes"
    assert result["usage"]["prompt_tokens"] == 19
    assert result["usage"]["completion_tokens"] == 3
    assert result["usage"]["total_tokens"] == 22
    assert "cache_read_tokens" not in result["usage"]
    assert isinstance(events[-1], leases.Complete)
    assert (events[-1].output_tokens, events[-1].cached_tokens_reported) == (3, 0)


async def test_later_tokens_without_usage_do_not_reuse_an_earlier_total():
    async def generate(**kwargs):
        yield _frame({"content": "first"}, 3)
        yield _frame({"content": " more"})
        yield _frame({}, finish="stop")
        yield "data: [DONE]"

    async with _engine() as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        result = await engine.chat_completion(ASK)
    assert events[-1].output_tokens == result["usage"]["completion_tokens"] == 4
    assert result["usage"]["total_tokens"] == 16


async def test_nonstream_lease_keeps_logprobs_across_frames():
    tokens = [{"token": "{", "logprob": -0.2}, {"token": "}", "logprob": -0.4}]

    async def generate(**kwargs):
        assert kwargs["json"]["logprobs"] is True
        for token in tokens:
            choice = {"delta": {"content": token["token"]}, "logprobs": {"content": [token]}}
            yield "data: " + json.dumps({"choices": [choice]})
        yield _frame({}, 2, "stop")
        yield "data: [DONE]"

    async with _engine(
        supported_params=["logprobs"], admission_json_formats=True, supports_structured_output=True
    ) as (engine, _):
        engine.http = MagicMock(stream_post=generate)
        result = await engine.chat_completion(
            ASK, logprobs=True, response_format={"type": "json_object"}
        )
    [choice] = result["choices"]
    assert choice["message"]["content"] == "{}"
    assert choice["logprobs"] == {"content": tokens}


async def test_nonstream_tool_call_uses_same_template_and_counts_only_output_without_usage():
    tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
    call = {
        "index": 0,
        "id": "call",
        "type": "function",
        "function": {"name": "search", "arguments": "{}"},
    }

    async def generate(**kwargs):
        assert kwargs["json"]["tools"] == tools
        yield _frame({"role": "assistant"})
        yield _frame({"tool_calls": [call]})
        yield _frame({}, finish="tool_calls")
        yield "data: [DONE]"

    async with _engine() as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        result = await engine.chat_completion(ASK, tools=tools, tool_choice="auto")
    assert events[0].tools == tools
    assert result["choices"][0]["message"]["tool_calls"][0]["id"] == "call"
    assert isinstance(events[-1], leases.Complete)
    assert events[-1].output_tokens == 1
    assert events[-1].cached_tokens_reported is None


async def test_messages_stream_and_whole_reply_reuse_a_connection_without_a_cloud_cutoff():
    async def generate(**kwargs):
        yield _frame({"content": "ok"}, 1)
        yield _frame({}, 1, "stop")
        yield "data: [DONE]"

    body = {"model": "m", "messages": ASK, "max_tokens": 12}
    async with _engine() as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        whole = await engine.messages(body, request_id="whole")
        stream = [frame async for frame in engine.stream_messages(body, request_id="stream")]
    assert whole["content"][0]["text"] == "ok"
    assert b"message_stop" in stream[-1]
    requests = [e for e in events if isinstance(e, leases.Acquire)]
    assert [e.seq for e in requests] == [1, 2]
    assert all(e.remote_ttft_ms == math.inf for e in requests)
    assert sum(isinstance(e, leases.Complete) for e in events) == 2


@pytest.mark.parametrize("mode", ["client_disconnect", "control_disconnect", "primed_error"])
async def test_abandoned_or_failed_stream_closes_http_and_aborts_lease(mode):
    closed = False

    async def generate(**kwargs):
        nonlocal closed
        try:
            if mode == "primed_error":
                yield 'data: {"error":{"message":"failed","code":500}}'
            else:
                yield _frame({"content": "partial"}, 3)
                yield _frame({"content": "after disconnect"}, 4)
            pytest.fail("must not pull another engine frame")
        finally:
            closed = True

    async with _engine() as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        stream = engine.stream_chat_completion(ASK)
        if mode == "primed_error":
            with pytest.raises(aiohttp.ClientError):
                await anext(stream)
        else:
            first = await anext(stream)
            assert isinstance(first, dict)
            assert first["choices"][0]["delta"]["content"] == "partial"
            if mode == "control_disconnect":
                # The next token must not reach the caller after the lease connection closes.
                await close_nimbus_lease_clients()
                with pytest.raises(aiohttp.ClientConnectionError):
                    await anext(stream)
            else:
                await stream.aclose()
        assert closed
    if mode == "control_disconnect":
        assert not any(isinstance(e, leases.Complete) for e in events)
        return
    end = events[-1]
    assert isinstance(end, leases.Release) and end.abort
    assert end.ended == ("failed" if mode == "primed_error" else "cancelled")
    if mode == "client_disconnect":
        assert end.output_tokens == 3


@pytest.mark.parametrize(
    "mode", ["declined", "declined_routewise", "acquire_error", "key_rotation", "disconnect"]
)
async def test_only_decline_is_an_offload_and_one_grant_never_retries_the_engine(mode, monkeypatch):
    reply = None
    params = {"cloud_ttft": {"fixed_ms": 400, "per_input_token_ms": 0.1}}
    if mode == "declined_routewise":
        params["routewise"] = {}
    if mode.startswith("declined"):
        reply = leases.DeclinedFrame(1, "r1", "declined_at_cutoff", 100)
    elif mode == "acquire_error":
        reply = leases.AcquireError(1, 503, "unavailable")
    async with _engine(reply, api_keys=["first-key", "second-key"]) as (engine, events):
        session = MagicMock()
        session.post.return_value.__aenter__.side_effect = (
            aiohttp.ServerDisconnectedError()
            if mode == "disconnect"
            else aiohttp.ClientResponseError(MagicMock(), (), status=429)
        )
        engine.http = AsyncHTTPClient()
        monkeypatch.setattr(engine.http, "_ensure_session", AsyncMock(return_value=session))
        cloud = OpenAICompatAdapter(
            ModelConfig(id="m", name="m", provider="cloud", base_url="https://cloud.example/v1")
        )
        cloud.chat_completion = AsyncMock(
            return_value=cloud.format_response(content="remote", model="m")
        )
        table = FixedRouter()
        table.register_route("m", [(engine, 1.0), (cloud, 1.0)])
        router = build_router("nimbus", params)
        router.attach_route_table(table, model_scope={"m"})
        await router.start()
        try:
            result = await router.chat_completion("m", ASK)
        finally:
            await router.stop()
    cloud.chat_completion.assert_awaited_once()
    assert sum(isinstance(e, leases.Acquire) for e in events) == 1
    assert session.post.call_count == (0 if reply else 1)
    if reply is None:
        assert isinstance(events[-1], leases.Release) and events[-1].abort
    if mode.startswith("declined"):
        assert result["_routing"]["offload"] == "declined_at_cutoff"
        assert not result["_routing"].get("failed_attempts")
    else:
        assert result["_routing"]["fallback"]
        assert "offload" not in result["_routing"]


async def test_failed_key_is_muted_for_the_next_grant_without_replaying_the_first():
    sent = []

    async def generate(**kwargs):
        sent.append(kwargs["headers"]["Authorization"])
        if len(sent) == 1:
            raise aiohttp.ClientResponseError(MagicMock(), (), status=401)
        yield _frame({"content": "ok"}, 1, "stop")
        yield "data: [DONE]"

    async with _engine(api_keys=["first-key", "second-key"]) as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        with pytest.raises(aiohttp.ClientResponseError) as exc:
            await engine.chat_completion(ASK)
        assert exc.value.status == 401
        assert sent == ["Bearer first-key"]
        await engine.chat_completion(ASK)

    assert sent == ["Bearer first-key", "Bearer second-key"]
    assert sum(isinstance(e, leases.Acquire) for e in events) == 2
    assert sum(isinstance(e, leases.Sent) for e in events) == 2
    assert isinstance(events[-1], leases.Complete)


async def test_tool_calls_streamed_in_pieces_come_back_whole():
    async def generate(**kwargs):
        assert kwargs["json"]["stream"] is True
        first = {
            "index": 0,
            "id": "call_a",
            "type": "function",
            "function": {"name": "read", "arguments": ""},
        }
        second = {
            "index": 1,
            "id": "call_b",
            "type": "function",
            "function": {"name": "list", "arguments": "{}"},
        }
        yield _frame({"tool_calls": [first]})
        for part in ('{"path":', ' "a.py"}'):
            yield _frame({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
        yield _frame({"tool_calls": [second]})
        yield _frame({}, finish="tool_calls")
        yield "data: [DONE]"

    async with _engine() as (engine, events):
        engine.http = MagicMock(stream_post=generate)
        reply = await engine.chat_completion(ASK)
    assert isinstance(events[-1], leases.Complete)
    [choice] = reply["choices"]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] is None
    first, second = choice["message"]["tool_calls"]
    assert (first["id"], first["function"]["name"]) == ("call_a", "read")
    assert json.loads(first["function"]["arguments"]) == {"path": "a.py"}
    assert (second["id"], second["function"]) == ("call_b", {"name": "list", "arguments": "{}"})


@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_http_409_with_nimbus_body_remains_an_upstream_error(mode):
    async def check_conflict(adapter):
        error = aiohttp.ClientResponseError(MagicMock(), (), status=409)
        error.error_body = json.dumps(  # type: ignore[attr-defined]
            {
                "error": {"type": "nimbus_declined", "code": "declined_at_cutoff"},
                "nimbus": {"request_id": "r17", "decision": "declined_at_cutoff"},
            }
        )
        adapter.http = MagicMock(json_post=AsyncMock(side_effect=error))
        adapter.http.stream_post.return_value.__anext__.side_effect = error
        with pytest.raises(aiohttp.ClientResponseError) as caught:
            if mode == "chat":
                await adapter.chat_completion(ASK)
            else:
                await anext(adapter.stream_chat_completion(ASK))
        assert caught.value is error

    plain = ModelConfig(id="m", name="m", provider="sglang", base_url="http://localhost:30000/v1")
    await check_conflict(OpenAICompatAdapter(plain))
    async with _engine() as (engine, events):
        await check_conflict(engine)
    acquire, sent, release = events
    assert isinstance(acquire, leases.Acquire)
    assert isinstance(sent, leases.Sent)
    assert isinstance(release, leases.Release) and release.abort and release.ended == "failed"


def test_admission_is_off_unless_declared_and_takes_one_value():
    route = {"id": "m", "name": "m", "provider": "sglang", "base_url": "http://localhost:30000/v1"}
    config = ModelConfig(**route)
    assert config.admission is None
    assert config.admission_lease_socket is None
    with pytest.raises(ValueError, match="admission"):
        ModelConfig(**route, admission="yes")
    with pytest.raises(ValueError, match="admission_lease_socket"):
        ModelConfig(**route, admission="nimbus", deployment_type="self_hosted")
    with pytest.raises(ValueError, match="admission_lease_socket"):
        ModelConfig(**route, admission_lease_socket="/run/nimbus/leases.sock")
    for incompatible in (
        {"deployment_type": "provider_api"},
        {"deployment_type": "self_hosted", "model_type": "embedding"},
    ):
        with pytest.raises(ValueError, match="self_hosted chat"):
            ModelConfig(
                **route,
                admission="nimbus",
                admission_lease_socket="/run/nimbus/leases.sock",
                **incompatible,
            )
