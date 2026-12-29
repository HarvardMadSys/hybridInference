"""Permanent counterexample & differential parity tests for msgspec streaming JSON.

Compares the stdlib ``json`` baseline (``HI_STREAM_MSGSPEC_JSON=0``) against
``msgspec`` (``HI_STREAM_MSGSPEC_JSON=1``) on the real ``OpenAICompatAdapter``,
``StreamSession``, ``ChatStream.frames_bytes()``, ``_response_events``, and
``OpenAIToAnthropicStreamTranslator`` pipelines.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from fastapi import HTTPException

from serving.adapters import openai_compat as openai_compat_mod
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter
from serving.http import AsyncHTTPClient
from serving.servers.routers.completions import ChatStream
from serving.servers.routers.responses import _response_events
from tests.fixtures.completions import _make_session

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

pytestmark = pytest.mark.unit


def _sse_chunk(
    delta: dict[str, Any],
    finish_reason: str | None = None,
    extra: dict[str, Any] | None = None,
    *,
    sep: bytes = b"\n\n",
) -> bytes:
    payload: dict[str, Any] = {
        "id": "up-1",
        "model": "internal",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if extra:
        payload.update(extra)
    return b"data: " + json.dumps(payload).encode("utf-8") + sep


class _TrackingGrant:
    """Nimbus grant double that tracks observe/complete counts and open leaks."""

    def __init__(self, tracker: _LeaseTracker, prompt_tokens: int = 12) -> None:
        self._tracker = tracker
        self.prompt_tokens = prompt_tokens
        self.counted = 0
        self.final: int | None = None
        self.closed = False

    def sent(self) -> None:
        pass

    def observe(self, produced: int) -> int:
        self.counted += produced
        return self.counted

    def complete(self, total: int, _kind: Any = None) -> None:
        self.final = total


class _LeaseTracker:
    """Tracks all Nimbus leases opened during a test to guarantee zero leaks."""

    def __init__(self) -> None:
        self.active = 0
        self.grants: list[_TrackingGrant] = []

    @asynccontextmanager
    async def engine_lease(self, *_args: Any, **_kwargs: Any):
        grant = _TrackingGrant(self)
        self.active += 1
        self.grants.append(grant)
        try:
            yield grant
        finally:
            grant.closed = True
            self.active -= 1


class _StreamSlotTracker:
    """Tracks a ChatStream lease/slot to guarantee zero leaked slots."""

    def __init__(self) -> None:
        self.active = 1
        self.bound = False

    def bind_current_task(self) -> None:
        self.bound = True

    def release(self) -> None:
        if self.active > 0:
            self.active -= 1


@asynccontextmanager
async def _loopback_server(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
):
    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    app.router.add_post("/scenario/{idx}/v1/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        yield port
    finally:
        await runner.cleanup()


def _set_msgspec_env(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setenv("HI_STREAM_MSGSPEC_JSON", "1" if enabled else "0")
    monkeypatch.delenv("HI_STREAM_BATCH_CODEC", raising=False)
    monkeypatch.delenv("HI_STREAM_CODEC_BACKEND", raising=False)


def _normalize_chat_events(wire: bytes) -> list[Any]:
    """Parse SSE bytes into normalized objects independent of spacing or fresh ids."""
    text = wire.decode("utf-8")
    events: list[Any] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        for line in block.split("\n"):
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload == "[DONE]":
                    events.append("[DONE]")
                else:
                    obj = json.loads(payload)
                    if isinstance(obj, dict):
                        obj.pop("id", None)
                        obj.pop("created", None)
                    events.append(obj)
    return events


def _normalize_anthropic_events(wire: bytes) -> list[tuple[str, Any]]:
    """Parse SSE bytes (Anthropic or Responses) into normalized (event_name, payload) pairs."""
    text = wire.decode("utf-8")
    out: list[tuple[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        ev_name = ""
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        obj = json.loads("\n".join(data_lines))
        if isinstance(obj, dict):
            if isinstance(obj.get("message"), dict):
                obj["message"].pop("id", None)
            if "item_id" in obj:
                obj["item_id"] = "<id>"
            if isinstance(obj.get("item"), dict) and "id" in obj["item"]:
                obj["item"]["id"] = "<id>"
            if isinstance(obj.get("response"), dict) and isinstance(
                obj["response"].get("output"), list
            ):
                for item in obj["response"]["output"]:
                    if isinstance(item, dict) and "id" in item:
                        item["id"] = "<id>"
        out.append((ev_name, obj))
    return out


def _normalize_log_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    resp = row.get("response")
    if isinstance(resp, dict):
        resp = dict(resp)
        resp.pop("id", None)
        resp.pop("created", None)
    return {
        "status_code": row.get("status_code"),
        "usage": row.get("usage"),
        "usage_estimated": row.get("metadata", {}).get("usage_estimated"),
        "response": resp,
    }


def _extract_charged_tokens(cost_tracker: MagicMock) -> dict[str, Any] | None:
    if not cost_tracker.charge.call_args:
        return None
    kw = cost_tracker.charge.call_args.kwargs
    return {
        "prompt_tokens": kw.get("prompt_tokens"),
        "completion_tokens": kw.get("completion_tokens"),
        "total_tokens": kw.get("total_tokens"),
        "reasoning_tokens": kw.get("reasoning_tokens"),
    }


# ---------------------------------------------------------------------------
# Permanent tests for ALL 7 Round-1 & Round-2 counterexamples
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("frames_mode", ["frames", "frames_bytes"])
@pytest.mark.parametrize("msgspec_enabled", [False, True])
async def test_counterexample_1_chat_disconnect_after_intermediate_usage_bills_estimated_182(
    monkeypatch: pytest.MonkeyPatch,
    frames_mode: str,
    msgspec_enabled: bool,
) -> None:
    """Client disconnect (499) after intermediate usage + 420 trailing chars bills estimated 182."""
    _set_msgspec_env(monkeypatch, msgspec_enabled)
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.5")
    done = asyncio.Event()

    async def handler(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(
            _sse_chunk(
                {"content": "hello"},
                extra={"usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13}},
            )
        )
        await asyncio.sleep(0.01)
        await resp.write(_sse_chunk({"content": "abc def ghi jkl mno pqr stu vwx yz " * 12}))
        await done.wait()
        return resp

    async with _loopback_server(handler) as port:
        cfg = ModelConfig(
            id="demo",
            name="demo",
            provider="openai",
            base_url=f"http://127.0.0.1:{port}/v1",
            provider_model_id="internal",
            api_key="test-key",
            processor="default",
        )
        adapter = OpenAICompatAdapter(cfg)
        adapter.http = AsyncHTTPClient()
        logger_mock = MagicMock()
        session = _make_session(completions_logger=logger_mock)

        async def routed():
            yield {
                "_routing": {
                    "provider": "openai",
                    "endpoint_id": "demo-api",
                    "base_url": cfg.base_url,
                }
            }
            async with aclosing(
                adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
            ) as raw:
                async for piece in raw:
                    yield piece

        stream = ChatStream(
            session=session,
            adapter_chunks=routed(),
            buffered=False,
            request_id="demo",
            model="demo",
            request_headers={},
            provider_header=None,
        )
        try:
            await stream.prime()
            body = stream.frames_bytes() if frames_mode == "frames_bytes" else stream.frames()
            async for payload in body:
                if frames_mode == "frames_bytes":
                    assert isinstance(payload, bytes)
                if "abc def" in (
                    payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)
                ):
                    await body.aclose()
                    break

            row = logger_mock.schedule_log.call_args.args[1]
            assert row["status_code"] == 499
            assert session._dispatch.sent is True
            assert len(session._final_text) == 425
            assert row["metadata"].get("usage_estimated") is True
            assert row["usage"] == {
                "prompt_tokens": 9,
                "completion_tokens": 182,
                "total_tokens": 191,
            }
            assert session._cost_tracker.charge.call_args.kwargs["completion_tokens"] == 182
        finally:
            done.set()
            await stream.aclose()
            await adapter.http.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("frames_mode", ["frames", "frames_bytes"])
@pytest.mark.parametrize("msgspec_enabled", [False, True])
async def test_counterexample_2_done_sentinel_with_trailing_spaces(
    monkeypatch: pytest.MonkeyPatch,
    frames_mode: str,
    msgspec_enabled: bool,
) -> None:
    """``data: [DONE]  \\n\\n`` completes cleanly with HTTP 200 and a single finish_reason."""
    _set_msgspec_env(monkeypatch, msgspec_enabled)
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.5")

    async def handler(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(_sse_chunk({"content": "hello"}) + b"data: [DONE]  \n\n")
        return resp

    async with _loopback_server(handler) as port:
        cfg = ModelConfig(
            id="demo",
            name="demo",
            provider="openai",
            base_url=f"http://127.0.0.1:{port}/v1",
            provider_model_id="internal",
            api_key="test-key",
            processor="default",
        )
        adapter = OpenAICompatAdapter(cfg)
        adapter.http = AsyncHTTPClient()
        logger_mock = MagicMock()
        session = _make_session(completions_logger=logger_mock)
        stream = ChatStream(
            session=session,
            adapter_chunks=adapter.stream_chat_completion([{"role": "user", "content": "hi"}]),
            buffered=False,
            request_id="demo",
            model="demo",
            request_headers={},
            provider_header=None,
        )
        try:
            await stream.prime()
            body = stream.frames_bytes() if frames_mode == "frames_bytes" else stream.frames()
            frames = [chunk async for chunk in body]
            wire = b"".join(c if isinstance(c, bytes) else c.encode("utf-8") for c in frames)
            assert b"error" not in wire
            assert b"[DONE]" in wire
            assert wire.count(b'"stop"') == 1
            row = logger_mock.schedule_log.call_args.args[1]
            assert row["status_code"] == 200
            assert session._final_text == "hello"
        finally:
            await stream.aclose()
            await adapter.http.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("msgspec_enabled", [False, True])
async def test_counterexample_3_malformed_sse_json_masks_upstream_api_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    msgspec_enabled: bool,
) -> None:
    """Malformed SSE JSON warning masks the upstream API key and keeps error-frame handling."""
    _set_msgspec_env(monkeypatch, msgspec_enabled)
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.5")
    secret_key = "sk-super-secret-upstream-key-987654"

    async def handler(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        if req.match_info.get("idx") == "err429":
            await resp.write(b'data: invalid\n\ndata: {"error":{"code":429,"message":"slow"}}\n\n')
            return resp
        await resp.write(
            f'data: {{broken "key": "{secret_key}"}}\n\n'.encode()
            + _sse_chunk({"content": "ok"}, "stop")
            + b"data: [DONE]\n\n"
        )
        return resp

    async with _loopback_server(handler) as port:
        cfg = ModelConfig(
            id="demo",
            name="demo",
            provider="openai",
            base_url=f"http://127.0.0.1:{port}/v1",
            provider_model_id="internal",
            api_key=secret_key,
            processor="default",
        )
        adapter = OpenAICompatAdapter(cfg)
        adapter.http = AsyncHTTPClient()
        try:
            with caplog.at_level(logging.WARNING, logger="serving.adapters.openai_compat"):
                chunks = [
                    c
                    async for c in adapter.stream_chat_completion(
                        [{"role": "user", "content": "hi"}]
                    )
                ]
            warnings = [
                rec.getMessage()
                for rec in caplog.records
                if "Failed to parse chunk" in rec.getMessage()
            ]
            assert warnings
            assert all(secret_key not in msg for msg in warnings)
            assert any(
                isinstance(c, dict)
                and (c.get("choices") or [{}])[0].get("delta", {}).get("content") == "ok"
                for c in chunks
            )

            # Malformed line followed by 429 error frame raises HTTPException 429 on prime().
            cfg_err = ModelConfig(
                id="demo",
                name="demo",
                provider="openai",
                base_url=f"http://127.0.0.1:{port}/scenario/err429/v1",
                provider_model_id="internal",
                api_key=secret_key,
                processor="default",
            )
            adapter_err = OpenAICompatAdapter(cfg_err)
            adapter_err.http = adapter.http
            session = _make_session()
            stream = ChatStream(
                session=session,
                adapter_chunks=adapter_err.stream_chat_completion(
                    [{"role": "user", "content": "hi"}]
                ),
                buffered=False,
                request_id="rid-429",
                model="demo",
                request_headers={},
                provider_header=None,
            )
            try:
                with pytest.raises(HTTPException) as exc_info:
                    await stream.prime()
                assert exc_info.value.status_code == 429
            finally:
                await stream.aclose()
        finally:
            await adapter.http.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["chat", "messages"])
@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("trailer", [False, True])
async def test_counterexample_4_nimbus_partial_usage_all_8_combinations(
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    split: bool,
    trailer: bool,
) -> None:
    """All 8 (chat/messages x split/together x trailer) cases satisfy observe==complete==client==sink==4."""
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "2")
    frames = [
        _sse_chunk(
            {"content": "first"},
            extra={"usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}},
        ),
        _sse_chunk({"content": "more"}),
        _sse_chunk({}, "stop"),
        b"data: [DONE]\n\n",
    ]
    if trailer:
        frames.insert(2, _sse_chunk({}, extra={"usage": {"prompt_tokens": 12}}))

    async def handler(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        if split:
            for item in frames:
                await resp.write(item)
                await asyncio.sleep(0.005)
        else:
            await resp.write(b"".join(frames))
        return resp

    results: dict[bool, dict[str, Any]] = {}
    async with _loopback_server(handler) as port:
        for msgspec_enabled in (False, True):
            _set_msgspec_env(monkeypatch, msgspec_enabled)
            tracker = _LeaseTracker()
            monkeypatch.setattr(openai_compat_mod, "engine_lease", tracker.engine_lease)
            cfg = ModelConfig(
                id="demo",
                name="demo",
                provider="local",
                base_url=f"http://127.0.0.1:{port}/v1",
                provider_model_id="internal",
                api_key="test-key",
                processor="default",
                admission="nimbus",
                deployment_type="self_hosted",
                admission_lease_socket="/tmp/fake.sock",
            )
            adapter = OpenAICompatAdapter(cfg)
            adapter.http = AsyncHTTPClient()
            try:
                messages = [{"role": "user", "content": "hi"}]
                if protocol == "messages":
                    sink: dict[str, Any] = {}
                    wire = b"".join(
                        [
                            chunk
                            async for chunk in adapter.stream_messages(
                                {
                                    "model": "demo",
                                    "messages": messages,
                                    "stream": True,
                                    "max_tokens": 40,
                                },
                                request_id="r",
                                usage_sink=sink,
                            )
                        ]
                    )
                    events = _normalize_anthropic_events(wire)
                    delta_usages = [
                        payload["usage"] for ev, payload in events if ev == "message_delta"
                    ]
                    assert delta_usages == [{"input_tokens": 12, "output_tokens": 4}]
                    assert sink["output_tokens"] == 4
                    assert sink["openai_usage"]["completion_tokens"] == 4
                    grant = tracker.grants[-1]
                    assert grant.counted == 4
                    assert grant.final == 4
                    assert tracker.active == 0
                    results[msgspec_enabled] = {
                        "events": events,
                        "counted": grant.counted,
                        "final": grant.final,
                        "sink_out": sink["output_tokens"],
                        "openai_comp": sink["openai_usage"]["completion_tokens"],
                    }
                else:
                    chunks = [c async for c in adapter.stream_chat_completion(messages)]
                    usage_chunk = next(
                        c for c in reversed(chunks) if isinstance(c, dict) and c.get("usage")
                    )
                    assert usage_chunk["usage"] == {
                        "prompt_tokens": 12,
                        "completion_tokens": 4,
                        "total_tokens": 16,
                    }
                    grant = tracker.grants[-1]
                    assert grant.counted == 4
                    assert grant.final == 4
                    assert tracker.active == 0
                    results[msgspec_enabled] = {
                        "usage": usage_chunk["usage"],
                        "counted": grant.counted,
                        "final": grant.final,
                    }
            finally:
                await adapter.http.close()

    assert results[True] == results[False]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["text", "tool"])
async def test_counterexample_5_responses_stream_preserves_text_and_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """/v1/responses streaming preserves text and tool calls before ``response.completed``."""
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "1")

    async def handler(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(_sse_chunk({"content": "hello"}))
        if kind == "tool":
            await resp.write(
                _sse_chunk(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "find", "arguments": "{}"},
                            }
                        ]
                    },
                    "tool_calls",
                    {"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
                )
            )
        else:
            await resp.write(
                _sse_chunk(
                    {"content": "world"},
                    "stop",
                    {"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
                )
            )
        await resp.write(b"data: [DONE]\n\n")
        return resp

    outputs: dict[bool, tuple[list[tuple[str, Any]], str]] = {}
    async with _loopback_server(handler) as port:
        for msgspec_enabled in (False, True):
            _set_msgspec_env(monkeypatch, msgspec_enabled)
            cfg = ModelConfig(
                id="demo",
                name="demo",
                provider="openai",
                base_url=f"http://127.0.0.1:{port}/v1",
                provider_model_id="internal",
                api_key="test-key",
                processor="default",
            )
            adapter = OpenAICompatAdapter(cfg)
            adapter.http = AsyncHTTPClient()
            session = _make_session()
            stream = ChatStream(
                session=session,
                adapter_chunks=adapter.stream_chat_completion([{"role": "user", "content": "hi"}]),
                buffered=False,
                request_id="demo",
                model="demo",
                request_headers={},
                provider_header=None,
            )
            try:
                await stream.prime()
                events_gen = _response_events(
                    stream.chunks(),
                    response_store=None,
                    body={},
                    model="demo",
                    response_id="resp-demo",
                    created_at=123,
                    previous_response_id=None,
                    store=False,
                    convo_messages=[],
                    user_id="u",
                )
                wire = b"".join([ev async for ev in events_gen])
                assert b"hello" in wire
                assert b"response.completed" in wire
                if kind == "tool":
                    assert b"call_1" in wire
                    assert session._final_text == "hello"
                else:
                    assert b"world" in wire
                    assert session._final_text == "helloworld"
                outputs[msgspec_enabled] = (_normalize_anthropic_events(wire), session._final_text)
            finally:
                await stream.aclose()
                await adapter.http.close()

    assert outputs[True] == outputs[False]


@pytest.mark.asyncio
async def test_counterexample_6_messages_tool_call_without_usage_estimates_output_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/v1/messages tool call without upstream usage emits stop_reason=tool_use and output_tokens>0."""
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "1")

    async def handler(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        await resp.write(
            _sse_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "find", "arguments": '{"file":"someFile.txt"}'},
                        }
                    ]
                }
            )
            + _sse_chunk({}, "stop")
            + b"data: [DONE]\n\n"
        )
        return resp

    outputs: dict[bool, tuple[list[tuple[str, Any]], int]] = {}
    async with _loopback_server(handler) as port:
        for msgspec_enabled in (False, True):
            _set_msgspec_env(monkeypatch, msgspec_enabled)
            cfg = ModelConfig(
                id="demo",
                name="demo",
                provider="local",
                base_url=f"http://127.0.0.1:{port}/v1",
                provider_model_id="internal",
                api_key="test-key",
                processor="default",
            )
            adapter = OpenAICompatAdapter(cfg)
            adapter.http = AsyncHTTPClient()
            try:
                sink: dict[str, Any] = {}
                wire = b"".join(
                    [
                        c
                        async for c in adapter.stream_messages(
                            {
                                "model": "demo",
                                "messages": [{"role": "user", "content": "hi"}],
                                "stream": True,
                                "max_tokens": 40,
                            },
                            request_id="r",
                            usage_sink=sink,
                        )
                    ]
                )
                events = _normalize_anthropic_events(wire)
                deltas = [payload for ev, payload in events if ev == "message_delta"]
                assert len(deltas) == 1
                assert deltas[0]["delta"]["stop_reason"] == "tool_use"
                assert deltas[0]["usage"]["output_tokens"] > 0
                assert sink["output_tokens"] == deltas[0]["usage"]["output_tokens"]
                outputs[msgspec_enabled] = (events, sink["output_tokens"])
            finally:
                await adapter.http.close()

    assert outputs[True] == outputs[False]


@pytest.mark.asyncio
@pytest.mark.parametrize("msgspec_enabled", [False, True])
async def test_counterexample_7_sse_comment_heartbeats_fire_idle_timeout_while_prefill_survives(
    monkeypatch: pytest.MonkeyPatch,
    msgspec_enabled: bool,
) -> None:
    """SSE comments after first token trigger UpstreamStreamIdleError; prefill comments do not."""
    _set_msgspec_env(monkeypatch, msgspec_enabled)
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "0.06")

    async def handler(req: web.Request) -> web.StreamResponse:
        kind = req.match_info.get("idx", "comments")
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        if kind == "prefill":
            await resp.write(b": hello\n\n")
            await asyncio.sleep(0.10)
            await resp.write(
                _sse_chunk({"content": "hello"})
                + _sse_chunk({"content": "world"}, "stop")
                + b"data: [DONE]\n\n"
            )
            return resp
        await resp.write(_sse_chunk({"content": "hello"}))
        for _ in range(10):
            await asyncio.sleep(0.012)
            await resp.write(b": heartbeat\n\n")
        return resp

    async with _loopback_server(handler) as port:
        http = AsyncHTTPClient()
        try:
            # 1. Mid-stream comment heartbeats trigger idle timeout -> in-band error + 500 log.
            cfg_idle = ModelConfig(
                id="demo",
                name="demo",
                provider="openai",
                base_url=f"http://127.0.0.1:{port}/scenario/comments/v1",
                provider_model_id="internal",
                api_key="test-key",
                processor="default",
            )
            adapter_idle = OpenAICompatAdapter(cfg_idle)
            adapter_idle.http = http
            logger_idle = MagicMock()
            session_idle = _make_session(completions_logger=logger_idle)
            stream_idle = ChatStream(
                session=session_idle,
                adapter_chunks=adapter_idle.stream_chat_completion(
                    [{"role": "user", "content": "hi"}]
                ),
                buffered=False,
                request_id="idle-1",
                model="demo",
                request_headers={},
                provider_header=None,
            )
            try:
                await stream_idle.prime()
                wire = b"".join([c async for c in stream_idle.frames_bytes()])
                assert b"error" in wire
                assert b"[DONE]" not in wire
                assert wire.count(b'"stop"') == 0
                assert logger_idle.schedule_log.call_args.args[1]["status_code"] == 500
            finally:
                await stream_idle.aclose()

            # 2. Prefill comment before first token survives past idle timeout.
            cfg_pre = ModelConfig(
                id="demo",
                name="demo",
                provider="openai",
                base_url=f"http://127.0.0.1:{port}/scenario/prefill/v1",
                provider_model_id="internal",
                api_key="test-key",
                processor="default",
            )
            adapter_pre = OpenAICompatAdapter(cfg_pre)
            adapter_pre.http = http
            logger_pre = MagicMock()
            session_pre = _make_session(completions_logger=logger_pre)
            stream_pre = ChatStream(
                session=session_pre,
                adapter_chunks=adapter_pre.stream_chat_completion(
                    [{"role": "user", "content": "hi"}]
                ),
                buffered=False,
                request_id="pre-1",
                model="demo",
                request_headers={},
                provider_header=None,
            )
            try:
                await stream_pre.prime()
                wire_pre = b"".join([c async for c in stream_pre.frames_bytes()])
                assert b"[DONE]" in wire_pre
                assert logger_pre.schedule_log.call_args.args[1]["status_code"] == 200
                assert session_pre._final_text == "helloworld"
            finally:
                await stream_pre.aclose()
        finally:
            await http.close()


# ---------------------------------------------------------------------------
# Randomized Adversarial TCP-Split & Client-Disconnect Differential Harness
# (>= 200 seeded scenarios across real ChatStream and /v1/messages pipelines)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _AdversarialScenario:
    seed: int
    wire_splits: list[bytes]
    disconnect_after: int | None
    use_nimbus: bool
    strict_openai: bool
    hang_after_writes: bool


def _split_wire_adversarially(raw: bytes, rng: random.Random) -> list[bytes]:
    """Slice raw SSE bytes into adversarial TCP chunks (1-byte, mid-UTF-8, CRLF, bursts)."""
    mode = rng.choice(["one_byte", "mid_utf8_and_crlf", "random_small", "single_burst", "mixed"])
    if mode == "single_burst" or len(raw) <= 1:
        return [raw]
    if mode == "one_byte":
        # 1-byte chunks for the first 120 bytes (covers SSE headers & multibyte chars), then 3-7B.
        out: list[bytes] = []
        pos = 0
        while pos < len(raw):
            step = 1 if pos < 120 else rng.randint(3, 19)
            out.append(raw[pos : pos + step])
            pos += step
        return out
    if mode == "mid_utf8_and_crlf":
        # Explicitly split inside multibyte UTF-8 sequences (>= 0x80) and between \r and \n.
        cuts: list[int] = [0]
        for idx in range(1, len(raw)):
            if (
                (raw[idx - 1] == 0x0D and raw[idx] == 0x0A)
                or (raw[idx - 1] >= 0xC0 and raw[idx] >= 0x80)
                or rng.random() < 0.08
            ):
                cuts.append(idx)
        cuts.append(len(raw))
        return [raw[a:b] for a, b in itertools.pairwise(cuts) if b > a]
    if mode == "random_small":
        out = []
        pos = 0
        while pos < len(raw):
            step = rng.randint(1, 29)
            out.append(raw[pos : pos + step])
            pos += step
        return out
    # mixed: alternating small and burst chunks
    out = []
    pos = 0
    while pos < len(raw):
        step = rng.choice([1, 2, 5, 17, 64, 256])
        out.append(raw[pos : pos + step])
        pos += step
    return out


def _build_adversarial_scenario(seed: int) -> _AdversarialScenario:
    rng = random.Random(seed)
    use_crlf = rng.random() < 0.35
    sep = b"\r\n\r\n" if use_crlf else b"\n\n"
    line_end = b"\r\n" if use_crlf else b"\n"

    frames: list[bytes] = []
    if rng.random() < 0.3:
        frames.append(b": prefill comment" + sep)

    frames.append(_sse_chunk({"role": "assistant"}, sep=sep))

    # Optional reasoning tokens (using all 3 upstream reasoning field aliases).
    if rng.random() < 0.45:
        rkey = rng.choice(["reasoning_content", "reasoning", "thinking"])
        for piece in rng.sample(["plan ", "中文思考 ", "🚀 ", "step-2"], k=rng.randint(1, 3)):
            frames.append(_sse_chunk({rkey: piece}, sep=sep))

    # Optional malformed line or SSE comment mid-stream.
    if rng.random() < 0.25:
        frames.append(b": keepalive" + sep)
    if rng.random() < 0.2:
        frames.append(b"data: {not-json-sk-secret}" + sep)

    # Content tokens (including UTF-8, quotes, escapes, literal "[DONE]").
    vocab = [
        "hello ",
        "world ",
        "中文测试 ",
        "🚀🎉 ",
        'quote "x" \\n ',
        "[DONE]",
        "after-done ",
        "abc def ghi ",
    ]
    n_tok = rng.randint(1, 6)
    for idx in range(n_tok):
        extra: dict[str, Any] | None = None
        if idx == 0 and rng.random() < 0.45:
            # Intermediate usage followed by more output (counterexample pattern).
            extra = {
                "usage": {
                    "prompt_tokens": 14,
                    "completion_tokens": rng.randint(1, 3),
                    "total_tokens": 16,
                }
            }
        frames.append(_sse_chunk({"content": rng.choice(vocab)}, extra=extra, sep=sep))
        if rng.random() < 0.2:
            frames.append(b": mid-comment" + sep)

    # Optional multi-tool calls (split JSON arguments across chunks).
    has_tools = rng.random() < 0.35
    if has_tools:
        frames.append(
            _sse_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call_a_{seed}",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"q":'},
                        }
                    ]
                },
                sep=sep,
            )
        )
        frames.append(
            _sse_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 1,
                            "id": f"call_b_{seed}",
                            "type": "function",
                            "function": {"name": "calc", "arguments": '{"n":42}'},
                        }
                    ]
                },
                sep=sep,
            )
        )
        frames.append(
            _sse_chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "function": {"arguments": '"中文🚀"}'},
                        }
                    ]
                },
                sep=sep,
            )
        )

    # Optional prompt-only usage trailer or mid-stream error or normal finish.
    mid_stream_error = rng.random() < 0.12
    disconnect_after: int | None = None
    hang_after_writes = False
    if mid_stream_error:
        if rng.random() < 0.5:
            frames.append(
                b"data: "
                + json.dumps({"error": {"code": 502, "message": "upstream boom"}}).encode()
                + sep
            )
        else:
            frames.append(_sse_chunk({}, finish_reason="error", sep=sep))
    else:
        usage_kind = rng.choice(["full", "prompt_only_trailer", "none"])
        finish_reason = "tool_calls" if has_tools and rng.random() < 0.5 else "stop"
        if usage_kind == "full":
            frames.append(
                _sse_chunk(
                    {},
                    finish_reason=finish_reason,
                    extra={
                        "usage": {
                            "prompt_tokens": 14,
                            "completion_tokens": n_tok + (4 if has_tools else 1),
                            "total_tokens": 14 + n_tok + (4 if has_tools else 1),
                        }
                    },
                    sep=sep,
                )
            )
        elif usage_kind == "prompt_only_trailer":
            frames.append(_sse_chunk({}, extra={"usage": {"prompt_tokens": 14}}, sep=sep))
            frames.append(_sse_chunk({}, finish_reason=finish_reason, sep=sep))
        else:
            frames.append(_sse_chunk({}, finish_reason=finish_reason, sep=sep))

        done_line = b"data: [DONE]  " if rng.random() < 0.4 else b"data: [DONE]"
        frames.append(done_line + line_end + line_end)

        if rng.random() < 0.22:
            disconnect_after = rng.randint(1, 3)

    raw = b"".join(frames)
    splits = _split_wire_adversarially(raw, rng)
    return _AdversarialScenario(
        seed=seed,
        wire_splits=splits,
        disconnect_after=disconnect_after,
        use_nimbus=rng.random() < 0.55,
        strict_openai=rng.random() < 0.35,
        hang_after_writes=hang_after_writes,
    )


@pytest.mark.asyncio
async def test_differential_adversarial_chat_stream_110_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """110 seeded adversarial ChatStream scenarios: HI_STREAM_MSGSPEC_JSON=0 vs 1 exact parity."""
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "5")
    scenarios = [_build_adversarial_scenario(10_000 + i) for i in range(110)]

    async def handler(req: web.Request) -> web.StreamResponse:
        sc = scenarios[int(req.match_info["idx"])]
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        for piece in sc.wire_splits:
            try:
                await resp.write(piece)
            except (ConnectionResetError, BrokenPipeError):
                break
        return resp

    async with _loopback_server(handler) as port:
        http = AsyncHTTPClient()
        try:
            for idx, sc in enumerate(scenarios):
                snapshots: dict[bool, dict[str, Any]] = {}
                for msgspec_enabled in (False, True):
                    _set_msgspec_env(monkeypatch, msgspec_enabled)
                    lease_tracker = _LeaseTracker()
                    monkeypatch.setattr(
                        openai_compat_mod, "engine_lease", lease_tracker.engine_lease
                    )
                    cfg_kwargs: dict[str, Any] = {}
                    if sc.use_nimbus:
                        cfg_kwargs = {
                            "admission": "nimbus",
                            "deployment_type": "self_hosted",
                            "admission_lease_socket": "/tmp/fake.sock",
                        }
                    cfg = ModelConfig(
                        id="demo",
                        name="demo",
                        provider="local" if sc.use_nimbus else "openai",
                        base_url=f"http://127.0.0.1:{port}/scenario/{idx}/v1",
                        provider_model_id="internal",
                        api_key="sk-secret",
                        processor="default",
                        **cfg_kwargs,
                    )
                    adapter = OpenAICompatAdapter(cfg)
                    adapter.http = http
                    headers = {"x-reasoning-passthrough": "false"} if sc.strict_openai else {}
                    logger_mock = MagicMock()
                    session = _make_session(completions_logger=logger_mock, request_headers=headers)
                    slot = _StreamSlotTracker()

                    async def routed(
                        adp: OpenAICompatAdapter = adapter, base_url: str = cfg.base_url
                    ):
                        yield {
                            "_routing": {
                                "provider": adp.config.provider,
                                "endpoint_id": "demo-api",
                                "base_url": base_url,
                            }
                        }
                        async with aclosing(
                            adp.stream_chat_completion([{"role": "user", "content": "hi"}])
                        ) as raw:
                            async for item in raw:
                                yield item

                    stream = ChatStream(
                        session=session,
                        adapter_chunks=routed(),
                        buffered=False,
                        request_id=f"chat-{idx}-{int(msgspec_enabled)}",
                        model="demo",
                        request_headers=headers,
                        provider_header=None,
                    )
                    stream._stream_lease = slot  # type: ignore[attr-defined]
                    prime_exc: tuple[str, int | None] | None = None
                    wire_chunks: list[bytes] = []
                    try:
                        try:
                            await stream.prime()
                        except HTTPException as exc:
                            prime_exc = ("HTTPException", exc.status_code)
                        except Exception as exc:
                            prime_exc = (type(exc).__name__, None)
                        else:
                            gen = stream.frames_bytes()
                            try:
                                async for frame in gen:
                                    assert isinstance(frame, bytes)
                                    wire_chunks.append(frame)
                                    if (
                                        sc.disconnect_after is not None
                                        and len(wire_chunks) >= sc.disconnect_after
                                    ):
                                        break
                            finally:
                                await gen.aclose()
                    finally:
                        await stream.aclose()

                    assert lease_tracker.active == 0, f"seed={sc.seed}: leaked Nimbus lease"
                    assert slot.active == 0, f"seed={sc.seed}: leaked stream slot"
                    row = (
                        logger_mock.schedule_log.call_args.args[1]
                        if logger_mock.schedule_log.call_args
                        else None
                    )
                    grant_summary = [(g.counted, g.final, g.closed) for g in lease_tracker.grants]
                    snapshots[msgspec_enabled] = {
                        "prime_exc": prime_exc,
                        "events": _normalize_chat_events(b"".join(wire_chunks)),
                        "log_row": _normalize_log_row(row),
                        "charged": _extract_charged_tokens(session._cost_tracker),
                        "grants": grant_summary,
                    }

                assert snapshots[True] == snapshots[False], f"Chat mismatch at seed={sc.seed}"
        finally:
            await http.close()


@pytest.mark.asyncio
async def test_differential_adversarial_messages_stream_110_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """110 seeded adversarial /v1/messages scenarios: HI_STREAM_MSGSPEC_JSON=0 vs 1 exact parity."""
    monkeypatch.setenv("STREAM_IDLE_TIMEOUT_SECONDS", "5")
    scenarios = [_build_adversarial_scenario(20_000 + i) for i in range(110)]

    async def handler(req: web.Request) -> web.StreamResponse:
        sc = scenarios[int(req.match_info["idx"])]
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        for piece in sc.wire_splits:
            try:
                await resp.write(piece)
            except (ConnectionResetError, BrokenPipeError):
                break
        return resp

    async with _loopback_server(handler) as port:
        http = AsyncHTTPClient()
        try:
            for idx, sc in enumerate(scenarios):
                snapshots: dict[bool, dict[str, Any]] = {}
                for msgspec_enabled in (False, True):
                    _set_msgspec_env(monkeypatch, msgspec_enabled)
                    lease_tracker = _LeaseTracker()
                    monkeypatch.setattr(
                        openai_compat_mod, "engine_lease", lease_tracker.engine_lease
                    )
                    cfg_kwargs: dict[str, Any] = {}
                    if sc.use_nimbus:
                        cfg_kwargs = {
                            "admission": "nimbus",
                            "deployment_type": "self_hosted",
                            "admission_lease_socket": "/tmp/fake.sock",
                        }
                    cfg = ModelConfig(
                        id="demo",
                        name="demo",
                        provider="local" if sc.use_nimbus else "openai",
                        base_url=f"http://127.0.0.1:{port}/scenario/{idx}/v1",
                        provider_model_id="internal",
                        api_key="sk-secret",
                        processor="default",
                        **cfg_kwargs,
                    )
                    adapter = OpenAICompatAdapter(cfg)
                    adapter.http = http
                    sink: dict[str, Any] = {}
                    wire_chunks: list[bytes] = []
                    stream_exc: str | None = None
                    gen = adapter.stream_messages(
                        {
                            "model": "demo",
                            "messages": [{"role": "user", "content": "hi"}],
                            "stream": True,
                            "max_tokens": 64,
                        },
                        request_id=f"msg-{idx}-{int(msgspec_enabled)}",
                        usage_sink=sink,
                    )
                    try:
                        async for chunk in gen:
                            assert isinstance(chunk, bytes)
                            wire_chunks.append(chunk)
                            if (
                                sc.disconnect_after is not None
                                and len(wire_chunks) >= sc.disconnect_after
                            ):
                                break
                    except Exception as exc:
                        stream_exc = type(exc).__name__
                    finally:
                        await gen.aclose()

                    assert lease_tracker.active == 0, f"seed={sc.seed}: leaked Nimbus lease"
                    grant_summary = [(g.counted, g.final, g.closed) for g in lease_tracker.grants]
                    snapshots[msgspec_enabled] = {
                        "stream_exc": stream_exc,
                        "events": _normalize_anthropic_events(b"".join(wire_chunks)),
                        "sink": {
                            "input_tokens": sink.get("input_tokens"),
                            "output_tokens": sink.get("output_tokens"),
                            "openai_usage": sink.get("openai_usage"),
                        },
                        "grants": grant_summary,
                    }

                assert snapshots[True] == snapshots[False], f"Messages mismatch at seed={sc.seed}"
        finally:
            await http.close()
