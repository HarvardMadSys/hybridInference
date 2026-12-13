"""Tests for the rejection_log helper."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.observability.rejection_log import (
    INFERENCE_PATH_PREFIXES,
    capture_rejected_prompt,
    extract_prompt_from_body,
    log_rejection,
)


def _fake_request(
    path: str = "/v1/chat/completions", headers: dict[str, str] | None = None
) -> MagicMock:
    """Minimal Request-shaped mock with the URL path the helper reads.

    ``request.app.state.services`` is pinned to ``None`` so the helper's
    auto-resolution falls through; tests that want services-backed
    behaviour pass ``log_store`` / ``runtime_settings`` as explicit kwargs.
    """
    req = MagicMock()
    req.url.path = path
    # Simulate the headers FastAPI requests expose; remote-IP helper reads them.
    req.headers = {"x-forwarded-for": "203.0.113.5", **(headers or {})}
    req.client = MagicMock()
    req.client.host = "127.0.0.1"
    # Pin services so MagicMock's auto-attribute creation doesn't shadow the
    # explicit-kwargs path.
    req.app.state.services = None
    return req


def _runtime_with(values: dict[str, bool]) -> MagicMock:
    """RuntimeSettings mock whose get_bool resolves per-key from *values*."""
    rs = MagicMock()
    rs.get_bool = AsyncMock(side_effect=lambda key: values.get(key, False))
    return rs


@pytest.fixture
def fake_log_store():
    store = MagicMock()
    store.log_request = AsyncMock(return_value=None)
    return store


@pytest.fixture
def runtime_on():
    rs = MagicMock()
    rs.get_bool = AsyncMock(return_value=True)
    return rs


@pytest.fixture
def runtime_off():
    rs = MagicMock()
    rs.get_bool = AsyncMock(return_value=False)
    return rs


@pytest.mark.asyncio
async def test_inference_prefixes_set():
    """The path-filter list covers every inference route.

    Both Anthropic Messages aliases must be present: the handler is
    registered at ``/v1/messages`` and ``/anthropic/v1/messages``, so
    omitting either drops rejections on that route.
    """
    assert "/v1/chat/completions" in INFERENCE_PATH_PREFIXES
    assert "/v1/completions" in INFERENCE_PATH_PREFIXES
    assert "/v1/embeddings" in INFERENCE_PATH_PREFIXES
    assert "/completion" in INFERENCE_PATH_PREFIXES
    assert "/v1/messages" in INFERENCE_PATH_PREFIXES
    assert "/anthropic/v1/messages" in INFERENCE_PATH_PREFIXES


@pytest.mark.asyncio
async def test_toggle_off_does_not_log(fake_log_store, runtime_off):
    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=runtime_off,
        request=_fake_request(),
        status_code=429,
        error_code="concurrency_limit_exceeded",
        reason="limit=1 role=free",
        user={"user_id": "u1", "role": "free"},
    )
    fake_log_store.log_request.assert_not_called()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"messages": [{"role": "user", "content": "hi"}]}, [{"role": "user", "content": "hi"}]),
        ({"input": "embed me"}, "embed me"),
        ({"prompt": "legacy completion"}, "legacy completion"),
        ({"model": "gpt-4"}, ""),
        ({"messages": []}, ""),
        ("not a dict", ""),
        (None, ""),
    ],
)
def test_extract_prompt_from_body(body, expected):
    assert extract_prompt_from_body(body) == expected


@pytest.mark.asyncio
async def test_log_store_none_is_noop(runtime_on):
    # Should not raise even though log_store is None.
    await log_rejection(
        log_store=None,
        runtime_settings=runtime_on,
        request=_fake_request(),
        status_code=429,
        error_code="quota_exceeded",
        reason="quota=1.0 spent=1.5",
        user={"user_id": "u1", "role": "free"},
    )
    runtime_on.get_bool.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_settings_none_is_noop(fake_log_store):
    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=None,
        request=_fake_request(),
        status_code=429,
        error_code="quota_exceeded",
        reason="x",
        user={"user_id": "u1"},
    )
    fake_log_store.log_request.assert_not_called()


@pytest.mark.asyncio
async def test_non_inference_path_is_noop(fake_log_store, runtime_on):
    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=runtime_on,
        request=_fake_request("/admin/settings"),
        status_code=401,
        error_code="auth_invalid",
        reason="missing key",
        user=None,
    )
    fake_log_store.log_request.assert_not_called()
    # We didn't even need to read the toggle.
    runtime_on.get_bool.assert_not_called()


@pytest.mark.asyncio
async def test_unauthenticated_user_is_not_persisted(fake_log_store, runtime_on):
    """401 auth challenges are not written to api_logs."""
    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=runtime_on,
        request=_fake_request("/v1/chat/completions"),
        status_code=401,
        error_code="auth_missing",
        reason="no header",
        user=None,
    )
    fake_log_store.log_request.assert_not_called()
    runtime_on.get_bool.assert_not_called()


def _real_request(
    body: bytes,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    chunks: list[dict] | None = None,
):
    """A real Starlette Request whose body arrives over the ASGI receive channel.

    Used instead of a mock because what these tests exercise *is* the body
    read: a mocked ``request.body()`` would not tell us whether the bounds hold.
    """
    from starlette.requests import Request

    if headers is None:
        headers = [(b"content-length", str(len(body)).encode())]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": headers,
        "client": ("203.0.113.9", 40000),
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
    }
    queue = list(chunks or [{"type": "http.request", "body": body, "more_body": False}])

    async def receive():
        if queue:
            return queue.pop(0)
        await asyncio.sleep(3600)  # stalls, like a client that never finishes

    return Request(scope, receive)


@pytest.mark.asyncio
async def test_capture_reads_the_body_of_a_request_rejected_pre_handler():
    """The prompt is recovered even though no handler ever parsed the body.

    Recovered as raw text, not a decoded object — see
    ``capture_rejected_prompt`` on why decoding attacker-chosen JSON here is
    unbounded in ways a byte cap cannot reach.
    """
    body = json.dumps({"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]}).encode()
    got = await capture_rejected_prompt(_real_request(body))
    assert got == body.decode()


@pytest.mark.asyncio
async def test_capture_truncates_rather_than_declining_an_oversized_cached_body():
    """A cached body is bounded by truncation, whatever its size or headers.

    Bytes already in hand need no length header to bound them, and a truncated
    prefix is more useful than nothing — the point of the row is showing what a
    refused caller sent.
    """
    raw = json.dumps({"messages": [{"role": "user", "content": "x" * 5000}]}).encode()
    request = _real_request(b"", headers=[(b"transfer-encoding", b"chunked")])
    request._body = raw
    got = await capture_rejected_prompt(request, max_chars=256)
    assert len(got) == 256
    assert got == raw[:256].decode()


@pytest.mark.asyncio
async def test_capture_bounds_a_decoded_expansion_bomb_to_its_wire_size():
    """A body that would explode when decoded costs only its text length.

    A wire-valid ~1 MiB array of tiny objects decodes into tens of MiB of Python
    objects, so a byte cap on the wire bounds nothing that matters. Returning
    text means the retained size *is* the length — no decode, no expansion.
    """
    raw = ('{"messages":[' + "{}," * 60_000 + "{}]}").encode()
    request = _real_request(b"")
    request._body = raw
    got = await capture_rejected_prompt(request, max_chars=4096)
    assert isinstance(got, str)
    assert len(got) == 4096


@pytest.mark.asyncio
async def test_capture_survives_a_deeply_nested_body():
    """A nesting bomb yields text instead of tripping a recursive sanitizer.

    Decoded and handed to the store, ~1000-deep nesting makes its recursive
    ``strip_null_bytes`` raise ``RecursionError``, which ``log_rejection``
    swallows — dropping the row and handing a blocked caller a way to suppress
    their own audit record. Text has nothing to recurse into.
    """
    raw = b'{"messages":' + b"[" * 1200 + b"]" * 1200 + b"}"
    request = _real_request(b"")
    request._body = raw
    got = await capture_rejected_prompt(request)
    assert isinstance(got, str)
    assert got.startswith('{"messages":[[[')


@pytest.mark.asyncio
async def test_capture_skips_a_body_with_no_declared_length():
    """Chunked uploads are skipped: their length is unknown until they finish.

    Reading one to completion would let a rejected client hold the read open for
    as long as it likes — the slowloris foothold these bounds exist to close.
    """
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
    request = _real_request(body, headers=[(b"transfer-encoding", b"chunked")])
    assert await capture_rejected_prompt(request) == ""


@pytest.mark.asyncio
async def test_capture_skips_when_transfer_encoding_is_present():
    """``Transfer-Encoding`` disqualifies a body even if a length is declared.

    RFC 9112 says ``Content-Length`` must be ignored when ``Transfer-Encoding``
    is present, so a length alongside it is not a bound worth trusting — and
    trusting it is how a "bounded" read becomes unbounded.
    """
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
    request = _real_request(
        body,
        headers=[
            (b"transfer-encoding", b"chunked"),
            (b"content-length", str(len(body)).encode()),
        ],
    )
    assert await capture_rejected_prompt(request) == ""


@pytest.mark.asyncio
async def test_capture_releases_its_slot_after_a_failed_read():
    """A timed-out read must not leak the slot it held."""
    import serving.observability.rejection_log as mod

    stalled = _real_request(
        b"",
        headers=[(b"content-length", b"200")],
        chunks=[{"type": "http.request", "body": b'{"messages":', "more_body": True}],
    )
    assert await capture_rejected_prompt(stalled, timeout_sec=0.01) == ""
    assert not mod._enrichment_slots.locked()
    body = json.dumps({"messages": [{"role": "user", "content": "after"}]}).encode()
    assert await capture_rejected_prompt(_real_request(body)) == body.decode()


@pytest.mark.asyncio
async def test_queue_rejection_log_drops_the_prompt_past_the_pending_cap(
    fake_log_store, runtime_on, monkeypatch
):
    """Over the cap the row is still written, without its prompt.

    A thin row beats worker memory growing with the flood. The reservation is
    taken synchronously, before the task exists, because a coroutine retains its
    arguments from creation — a check inside the task body would read zero while
    every queued prompt was already held.
    """
    import serving.observability.rejection_log as mod

    monkeypatch.setattr(mod, "REJECTED_PROMPT_MAX_PENDING_LOGS", 2)
    monkeypatch.setattr(mod, "_pending_prompt_logs", 0)

    messages = [{"role": "user", "content": "hi"}]
    kwargs = {
        "log_store": fake_log_store,
        "runtime_settings": runtime_on,
        "request": _fake_request(),
        "status_code": 429,
        "error_code": "ip_blocked",
        "reason": "auth_failures_exceeded",
        "user": None,
        "prompt": messages,
    }

    # Create (not yet await) two coroutines: both reserve, filling the cap.
    first = mod.queue_rejection_log(**kwargs)
    second = mod.queue_rejection_log(**kwargs)
    assert mod._pending_prompt_logs == 2

    # The third is created while the cap is full, so it carries no prompt.
    third = mod.queue_rejection_log(**kwargs)
    assert mod._pending_prompt_logs == 2

    await asyncio.gather(first, second, third)
    prompts = [c.kwargs["prompt"] for c in fake_log_store.log_request.await_args_list]
    assert prompts == [messages, messages, ""]
    # Reservations freed once the writes drained.
    assert mod._pending_prompt_logs == 0


@pytest.mark.asyncio
async def test_capture_skips_an_oversized_body():
    """A body larger than the cap is skipped rather than buffered."""
    body = json.dumps({"messages": [{"role": "user", "content": "x" * 5000}]}).encode()
    got = await capture_rejected_prompt(_real_request(body), max_body_bytes=1024)
    assert got == ""


@pytest.mark.asyncio
async def test_capture_skips_a_malformed_content_length():
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
    request = _real_request(body, headers=[(b"content-length", b"not-a-number")])
    assert await capture_rejected_prompt(request) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "untrusted_user",
    [
        pytest.param({"user_id": "u1", "role": "free", "authenticated": True}, id="free-key"),
        pytest.param(
            {
                "user_id": "owner",
                "role": "internal",
                "authenticated": True,
                "agent_grant_id": "grant-1",
            },
            id="agent-grant",
        ),
        pytest.param(None, id="unidentified"),
    ],
)
async def test_untrusted_probe_marker_does_not_suppress_rejection(fake_log_store, untrusted_user):
    """The probe header is caller-controlled: from anyone but an authenticated
    internal/admin key it must not mute the caller's own rejection row — nor
    tag it out of the probe-excluding aggregates.
    """
    rs = _runtime_with({"log_rejected_requests": True, "log_synthetic_probes": False})
    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=rs,
        request=_fake_request("/v1/embeddings", headers={"x-probe": "synthetic"}),
        status_code=429,
        error_code="concurrency_limit_exceeded",
        reason="limit=1",
        user=untrusted_user,
    )
    fake_log_store.log_request.assert_awaited_once()
    md = fake_log_store.log_request.await_args.kwargs["metadata"]
    assert "synthetic_probe" not in md


@pytest.mark.asyncio
async def test_a_rejected_grant_call_keeps_its_ledger_attribution(fake_log_store, runtime_on):
    """A refused call is still a call the grant made.

    The usage window counts recorded failures, and the cost report keys on the
    job column: a rejection row without either would vanish from both.
    """
    from datetime import datetime

    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=runtime_on,
        request=_fake_request(),
        status_code=429,
        error_code="concurrency_limit_exceeded",
        reason="too many concurrent requests",
        user={
            "user_id": "u1",
            "role": "pro",
            "agent_job_id": "thread:athr_1",
            "agent_grant_id": "agr_1",
        },
    )
    metadata = fake_log_store.log_request.call_args.kwargs["metadata"]
    assert metadata["rejection"] is True
    assert metadata["agent_job_id"] == "thread:athr_1"
    assert metadata["agent_grant_id"] == "agr_1"
    assert metadata["attribution_version"] == 1
    assert datetime.fromisoformat(metadata["request_started_at"]).tzinfo is not None


@pytest.mark.asyncio
async def test_an_ordinary_rejection_carries_no_grant_attribution(fake_log_store, runtime_on):
    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=runtime_on,
        request=_fake_request(),
        status_code=429,
        error_code="concurrency_limit_exceeded",
        reason="too many concurrent requests",
        user={"user_id": "u1", "role": "free"},
    )
    metadata = fake_log_store.log_request.call_args.kwargs["metadata"]
    assert not {"agent_grant_id", "request_started_at", "attribution_version"} & set(metadata)


# --- the row key ---------------------------------------------------------------
#
# ``api_logs.request_id`` is unique, and a row whose key is already there is not
# stored. A client chooses its own X-Request-ID, so it must not be the key.


async def _rejection_row(fake_log_store, runtime_on, **seed) -> dict:
    from serving.utils import context as req_ctx

    req_ctx.reset_request_scope(**seed)
    fake_log_store.log_request.reset_mock()
    await log_rejection(
        log_store=fake_log_store,
        runtime_settings=runtime_on,
        request=_fake_request("/v1/chat/completions"),
        status_code=429,
        error_code="concurrency_limit_exceeded",
        reason="limit=1",
        user={"user_id": "u1", "role": "free"},
        model_id="m",
    )
    return fake_log_store.log_request.await_args.kwargs


@pytest.mark.asyncio
async def test_a_client_chosen_request_id_is_not_the_row_key(fake_log_store, runtime_on):
    seed = {"request_id": "my-id", "client_request_id": "my-id"}
    first = await _rejection_row(fake_log_store, runtime_on, **seed)
    second = await _rejection_row(fake_log_store, runtime_on, **seed)

    assert first["request_id"].startswith("rej_")
    assert first["request_id"] != second["request_id"]
    assert first["metadata"]["client_request_id"] == "my-id"


@pytest.mark.asyncio
async def test_the_gateway_request_id_is_still_the_row_key(fake_log_store, runtime_on):
    row = await _rejection_row(
        fake_log_store, runtime_on, request_id="0123456789abcdef01234567", client_request_id=None
    )
    assert row["request_id"] == "0123456789abcdef01234567"
    assert "client_request_id" not in row["metadata"]
