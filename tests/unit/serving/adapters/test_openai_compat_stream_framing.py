"""End-to-end SSE framing between the HTTP reader and the adapter.

Every other ``_INCOMPLETE_STREAM_ERROR`` test stubs ``adapter.http.stream_post``
and hands the adapter pre-framed strings, so none of them can see a framing bug
in ``serving.http``. These drive the real reader over a fake socket instead --
the only shape that reproduces the production failure, where a wire-level frame
loss (not a truncated generation) surfaced to the circuit breaker as
``stream_exception``.
"""

from __future__ import annotations

import json

import aiohttp
import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter, UpstreamStreamError
from serving.http import AsyncHTTPClient


def _adapter() -> OpenAICompatAdapter:
    """An adapter wired to the real HTTP client (no ``stream_post`` stub)."""
    return OpenAICompatAdapter(
        ModelConfig(
            id="glm-5.2",
            name="GLM-5.2",
            provider="staging",
            base_url="http://mock.local/v1",
            provider_model_id="glm-5.2",
            processor="default",
            supported_params=["temperature", "max_tokens"],
        )
    )


class _Resp:
    """Fake aiohttp response streaming a scripted, byte-exact SSE body."""

    def __init__(self, chunks: list[bytes]):
        self._chunks = chunks
        self.content = self
        self.headers = {"Content-Type": "text/event-stream"}
        self.status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def iter_chunked(self, _n: int):
        for chunk in self._chunks:
            yield chunk


def _serve(monkeypatch, chunks: list[bytes]) -> None:
    async def fake_ensure(self):
        class _Session:
            def post(self, *_a, **_k):
                return _Resp(chunks)

        return _Session()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", fake_ensure)


def _frame(delta: dict, finish_reason: str | None = None) -> bytes:
    payload = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1234567890,
        "model": "glm-5.2",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(payload)}\n\n".encode()


async def _stream(adapter) -> list[dict | str]:
    return [
        chunk async for chunk in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_body_ending_on_done_without_blank_line_is_not_an_incomplete_stream(monkeypatch):
    """The production failure: a finished generation reported as truncated.

    ``[DONE]`` is this provider's only terminal signal -- no frame carries a
    ``finish_reason`` -- and the body ends after ``data: [DONE]\\n`` instead of
    the blank line SSE asks for. Losing that one frame left the adapter with
    neither terminal marker, so it raised ``_INCOMPLETE_STREAM_ERROR`` over a
    complete answer, and the router charged the endpoint a ``stream_exception``.
    """
    _serve(
        monkeypatch,
        [
            _frame({"role": "assistant"}),
            _frame({"content": "hi"}),
            b"data: [DONE]\n",  # no terminating blank line
        ],
    )

    chunks = await _stream(_adapter())

    assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"
    payloads = [c for c in chunks if isinstance(c, dict)]
    content = "".join(
        p["choices"][0]["delta"].get("content", "") for p in payloads if p.get("choices")
    )
    assert content == "hi"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_body_ending_on_finish_reason_without_done_is_not_incomplete(monkeypatch):
    """Same, for a provider whose last frame is the ``finish_reason`` chunk."""
    _serve(
        monkeypatch,
        [
            _frame({"content": "hi"}),
            _frame({}, finish_reason="stop").rstrip(b"\n"),
        ],
    )

    chunks = await _stream(_adapter())

    assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_genuinely_truncated_body_still_raises(monkeypatch):
    """The check still catches what it exists to catch.

    A half-received final frame is not rescued: it does not parse, so neither
    terminal flag is set and the adapter still reports the stream as incomplete
    rather than capping a partial answer with a fabricated ``[DONE]``.
    """
    _serve(
        monkeypatch,
        [
            _frame({"content": "hi"}),
            b'data: {"choices":[{"delta":{"content":"par',  # cut mid-JSON
        ],
    )

    chunks: list[dict | str] = []
    with pytest.raises(aiohttp.ClientError, match=r"ended without.*finish_reason.*\[DONE\]"):
        async for chunk in _adapter().stream_chat_completion([{"role": "user", "content": "hi"}]):
            chunks.append(chunk)

    assert all(not (isinstance(chunk, str) and chunk.strip() == "data: [DONE]") for chunk in chunks)


def _error_frame(error: dict) -> bytes:
    """An upstream's mid-stream error frame, as OpenAI-compatible servers send it."""
    return f"data: {json.dumps({'error': error})}\n\n".encode()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_null_error_on_a_content_chunk_is_not_an_error_frame(monkeypatch):
    """Several servers stamp ``"error": null`` on every delta. That is not a failure."""
    payload = {
        "model": "glm-5.2",
        "error": None,
        "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}],
    }
    _serve(
        monkeypatch,
        [
            f"data: {json.dumps(payload)}\n\n".encode(),
            _frame({}, finish_reason="stop"),
            b"data: [DONE]\n\n",
        ],
    )

    chunks = await _stream(_adapter())

    assert isinstance(chunks[-1], str) and chunks[-1].strip() == "data: [DONE]"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_error_frame_that_also_carries_a_finish_reason_of_error_raises(monkeypatch):
    """OpenRouter's mid-stream error: a top-level error *and* ``finish_reason: "error"``.

    It ends a stream that failed after tokens were sent with one frame holding
    both. ``"error"`` is not a finish, and the frame must not pass for a
    completed generation.
    """
    payload = {
        "id": "cmpl-abc123",
        "object": "chat.completion.chunk",
        "model": "glm-5.2",
        "error": {"code": "server_error", "message": "Provider disconnected unexpectedly"},
        "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}],
    }
    _serve(
        monkeypatch,
        [_frame({"content": "The answer is"}), f"data: {json.dumps(payload)}\n\n".encode()],
    )

    with pytest.raises(UpstreamStreamError) as excinfo:
        async for _ in _adapter().stream_chat_completion([{"role": "user", "content": "hi"}]):
            pass

    assert excinfo.value.status == 502
    assert "Provider disconnected unexpectedly" in str(excinfo.value)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_429_error_frame_releases_the_outbound_slot_as_a_429(monkeypatch):
    """The AIMD limiter shrinks only on a 429, so the slot must hear the frame's status."""
    released: list[int | None] = []

    class _Slot:
        def release(self, *, status_code=None):
            released.append(status_code)

    async def fake_slot(self, api_key):
        return _Slot()

    monkeypatch.setattr(OpenAICompatAdapter, "_acquire_upstream_slot", fake_slot)
    _serve(
        monkeypatch,
        [
            _frame({"content": "a"}),
            _error_frame({"message": "too many concurrent requests", "code": 429}),
        ],
    )

    with pytest.raises(UpstreamStreamError):
        async for _ in _adapter().stream_chat_completion([{"role": "user", "content": "hi"}]):
            pass

    assert released[0] == 429


@pytest.mark.unit
@pytest.mark.asyncio
async def test_plain_text_chunk_reuse_preserves_exact_make_stream_chunk_allowlist(monkeypatch):
    """Extra upstream keys and role/empty-reasoning fields are stripped on plain-text reuse."""
    noisy_frame = {
        "id": "up-1",
        "object": "chat.completion.chunk",
        "created": 111,
        "model": "upstream-name",
        "provider": "upstream-vendor",
        "system_fingerprint": "fp_123",
        "service_tier": "default",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "content": "hello",
                    "reasoning_content": "",
                    "extra_delta_key": "drop-me",
                },
                "finish_reason": None,
                "extra_choice_key": "drop-me",
            }
        ],
    }
    _serve(
        monkeypatch,
        [
            f"data: {json.dumps(noisy_frame)}\n\n".encode(),
            _frame({"content": " world"}),
            b"data: [DONE]\n\n",
        ],
    )
    chunks = await _stream(_adapter())
    content_chunks = [
        c
        for c in chunks
        if isinstance(c, dict) and c.get("choices") and c["choices"][0]["delta"].get("content")
    ]
    assert len(content_chunks) == 2
    for c, expected_text in zip(content_chunks, ("hello", " world"), strict=True):
        assert set(c.keys()) == {"id", "object", "created", "model", "choices"}
        assert c["model"] == "glm-5.2"
        assert len(c["choices"]) == 1
        assert set(c["choices"][0].keys()) == {"index", "delta", "finish_reason"}
        assert c["choices"][0]["delta"] == {"content": expected_text}
        assert c["choices"][0]["finish_reason"] is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_plain_text_chunk_reuse_strips_unknown_choice_keys_without_finish_reason(monkeypatch):
    """In-place chunk normalization must not leak unknown choice keys when finish_reason is absent."""
    adapter = _adapter()
    payload = {
        "id": "up-1",
        "object": "chat.completion.chunk",
        "created": 123,
        "model": "upstream-model",
        "choices": [
            {
                "index": 0,
                "delta": {"content": "hello"},
                "extra_vendor_field": "must-not-leak",
            }
        ],
    }

    async def fake_stream_post(*_args, **_kwargs):
        yield f"data: {json.dumps(payload)}"
        yield "data: [DONE]"

    monkeypatch.setattr(adapter.http, "stream_post", fake_stream_post)
    chunks = [c async for c in adapter.stream_chat_completion([{"role": "user", "content": "hi"}])]
    content_chunks = [c for c in chunks if isinstance(c, dict)]
    assert len(content_chunks) >= 1
    choice0 = content_chunks[0]["choices"][0]
    assert set(choice0.keys()) == {"index", "delta", "finish_reason"}
    assert choice0["finish_reason"] is None
    assert choice0["delta"] == {"content": "hello"}
