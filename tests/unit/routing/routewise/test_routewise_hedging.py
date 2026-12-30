"""Tests for RouteWise hedge dispatch and probability-target router wiring."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import inspect
import time
from datetime import UTC
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from llm_routewise.core import CheckpointBackupDispatch

from routing.endpoint_health import EndpointHealthRegistry
from routing.route_table import EffectiveRoute
from routing.routewise import hedging as hedging_module, router as router_module
from routing.routewise.config import RouteWiseConfig
from routing.routewise.hedging import (
    HedgedAdapter,
    HedgeStreamRaceTimeout,
)
from serving.adapters.dispatch_watch import (
    NO_FLOOR,
    DispatchRecord,
    report_hidden_reasoning,
    report_sent,
    report_usage,
)
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable


class _StaticRouteTable:
    """Small RouteTableView double for RouteWise hedge fixtures."""

    def __init__(self) -> None:
        self._routes: dict[str, tuple[tuple[Any, float], ...]] = {}

    def add(self, model_id: str, adapters: list[tuple[Any, float]]) -> None:
        self._routes[model_id] = tuple(adapters)

    def iter_effective_routes(self) -> tuple[EffectiveRoute, ...]:
        return tuple(
            EffectiveRoute(
                route_key=model_id,
                canonical_model_id=model_id,
                adapters=adapters,
            )
            for model_id, adapters in self._routes.items()
        )

    def canonical_id(self, model_id: str) -> str:
        return model_id


class _FakeEventSink:
    """Recording double for EndpointHealthRegistry's canonical outcome API."""

    def __init__(self) -> None:
        self.successes: list[str] = []
        self.failures: list[tuple[str, str]] = []
        self.failure_excs: list[BaseException | None] = []

    def record_success(self, endpoint_id: str, *, caller_id: str | None = None) -> None:
        del caller_id
        self.successes.append(endpoint_id)

    def record_failure(
        self,
        endpoint_id: str,
        *,
        reason: str = "error",
        detail: str | None = None,
        exc: BaseException | None = None,
        caller_id: str | None = None,
        caller_label: str | None = None,
    ) -> None:
        del caller_id, caller_label
        self.failures.append((endpoint_id, reason))
        self.failure_excs.append(exc)


class _ClientLeavesOnFailure(_FakeEventSink):
    """Cancels *request* in the loop turn after the failure of *endpoint_id* is recorded."""

    def __init__(self, endpoint_id: str) -> None:
        super().__init__()
        self.endpoint_id = endpoint_id
        self.request: asyncio.Task[Any] | None = None

    def record_failure(self, endpoint_id: str, **details: Any) -> None:
        super().record_failure(endpoint_id, **details)
        if endpoint_id == self.endpoint_id:
            asyncio.get_running_loop().call_soon(self.request.cancel, "client left")


@pytest.mark.unit
def test_optional_endpoint_wrapper_preserves_backup_sentinel_and_provider_fallback():
    adapter = _make_fake_adapter(provider="provider-a")
    adapter.config.endpoint_id = None

    assert hedging_module._endpoint_id_from_adapter(None) == "unknown-backup"
    assert hedging_module._endpoint_id_from_adapter(adapter) == "provider-a"


async def _fail(error: Exception) -> None:
    raise error


async def _await_a_failing_task(error: Exception) -> None:
    await hedging_module._safe_await_task(asyncio.ensure_future(_fail(error)))


async def _await_a_failed_task(error: Exception) -> None:
    task = asyncio.ensure_future(_fail(error))
    await asyncio.wait([task])
    await hedging_module._safe_await_task(task)


async def _close_a_failing_stream(error: Exception) -> None:
    async def _cannot_close() -> AsyncGenerator[str, None]:
        try:
            yield ""
        finally:
            raise error

    stream = _cannot_close()
    await stream.__anext__()
    await hedging_module._safe_aclose(stream)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "swallow", [_await_a_failing_task, _await_a_failed_task, _close_a_failing_stream]
)
async def test_an_error_the_hedge_swallows_leads_back_to_no_frame(swallow):
    """It would keep the request: the frames hold the task, and the task the error."""
    error = RuntimeError("ends in the hedge")

    try:
        raise ValueError
    except ValueError as handled:
        await swallow(error)
        # The error the caller goes on to raise is left alone.
        assert handled.__traceback__ is not None

    assert error.__traceback__ is None


class _StatusError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"HTTP {status}")


def _quota_pool(router):
    """Return the router's only quota pool (single-pool test fixtures)."""
    return next(iter(router.quota_pools.values()))


def _seed_quota_snapshots(router, *, used: float = 0.0) -> None:
    """Install a ready provider snapshot for every quota pool on the router."""
    from datetime import datetime

    from routing.routewise.quota import ProviderQuotaSnapshot

    now = datetime.now(UTC)
    for pool in router.quota_pools.values():
        router.quota_snapshots._snapshots[pool.source] = ProviderQuotaSnapshot(
            source=pool.source,
            used=used,
            limit=float(pool.policy.limit),
            reset_at=None,
            fetched_at=now,
        )
        router.quota_snapshots._local_increments[pool.source] = 0


def _conc_pool(router):
    """Return the router's only concurrency pool (single-pool test fixtures)."""
    return next(iter(router.concurrency_pools.values()))


def _make_model_config(
    model_id: str = "test-model",
    provider: str = "provider-a",
    endpoint_id: str = "test:ep-a",
) -> MagicMock:
    cfg = MagicMock()
    cfg.id = model_id
    cfg.provider = provider
    cfg.endpoint_id = endpoint_id
    cfg.base_url = f"https://{provider}.example/v1"
    cfg.pricing = {"prompt": "3.0", "completion": "15.0"}
    cfg.pricing_currency = "USD"
    cfg.provider_type = "on_demand"
    return cfg


def _make_fake_adapter(
    provider: str = "provider-a",
    endpoint_id: str | None = None,
    chat_result: dict[str, Any] | None = None,
    chat_delay: float = 0.0,
    chat_error: Exception | None = None,
    stream_chunks: list[dict[str, Any] | str] | None = None,
    stream_delay: float = 0.0,
    stream_error: Exception | None = None,
) -> MagicMock:
    """Create a mock adapter with async chat_completion and stream_chat_completion."""
    adapter = MagicMock()
    # Health/circuit outcomes are endpoint_id-keyed; derive a distinct
    # endpoint per provider so sink assertions can tell the legs apart.
    adapter.config = _make_model_config(
        provider=provider, endpoint_id=endpoint_id or f"test:{provider}"
    )

    if chat_result is None:
        chat_result = {"choices": [{"message": {"content": "hello"}}]}

    async def _chat(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if chat_delay > 0:
            await asyncio.sleep(chat_delay)
        if chat_error is not None:
            raise chat_error
        return chat_result

    adapter.chat_completion = _chat

    if stream_chunks is None:
        stream_chunks = [
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"content": "hello"}}]},
            {"choices": [{"delta": {"content": " world"}}]},
            "data: [DONE]\n\n",
        ]

    async def _stream(*args: Any, **kwargs: Any) -> AsyncGenerator[dict[str, Any] | str, None]:
        if stream_error is not None:
            raise stream_error
        for chunk in stream_chunks:
            if stream_delay > 0:
                await asyncio.sleep(stream_delay)
            yield chunk

    adapter.stream_chat_completion = _stream

    return adapter


def _warm_envelope(
    router: Any,
    *,
    lower: float = 0.0000001,
    upper: float = 0.001,
    model_id: str = "test-model",
) -> None:
    pool = router._routewise_pool(model_id)
    base_ts = time.time() - 1.0
    for _ in range(25):
        router.envelope.observe(pool, lower, now=base_ts)
    for _ in range(25):
        router.envelope.observe(pool, upper, now=base_ts)


async def _within_loop_turns(condition: Callable[[], bool], turns: int = 100) -> bool:
    """Run the event loop for up to *turns* iterations; return whether *condition* holds.

    The bound is in loop turns, not seconds. The hedge races in these tests
    take a fixed handful of turns however slowly the runner goes, so a stall
    cannot trip it. A wait on a gate the test holds outlasts the turns, and so
    does a wait on a timer longer than the turns themselves, which take
    microseconds each.
    """
    for _ in range(turns):
        if condition():
            return True
        await asyncio.sleep(0)
    return condition()


# ===========================================================================
# TestHedgedAdapterNonStreaming
# ===========================================================================


@pytest.mark.unit
class TestHedgedAdapterNonStreaming:
    @pytest.mark.asyncio
    async def test_primary_failure_is_recorded_once(self):
        """A failed primary leg is reported to endpoint health exactly once."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="fail-primary",
            chat_error=RuntimeError("primary failed"),
        )
        backup = _make_fake_adapter(
            provider="good-backup",
            chat_result={"source": "backup"},
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=0.01,
            event_sink=sink,
        )

        result = await hedged.chat_completion([{"role": "user", "content": "hi"}])

        assert result["source"] == "backup"
        assert sink.failures == [("test:fail-primary", "RuntimeError")]

    @pytest.mark.asyncio
    async def test_backup_failure_is_recorded_once(self):
        """A failed backup leg is reported to endpoint health exactly once."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="good-primary",
            chat_delay=0.05,
            chat_result={"source": "primary"},
        )
        backup = _make_fake_adapter(
            provider="fail-backup",
            chat_error=RuntimeError("backup failed"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=0.001,
            event_sink=sink,
        )

        result = await hedged.chat_completion([{"role": "user", "content": "hi"}])

        assert result["source"] == "primary"
        assert sink.failures == [("test:fail-backup", "RuntimeError")]

    @pytest.mark.asyncio
    async def test_both_fail_primary_error_raised(self):
        """Both fail -> primary's error is re-raised."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="fail-primary",
            chat_error=RuntimeError("primary boom"),
        )
        backup = _make_fake_adapter(
            provider="fail-backup",
            chat_error=ValueError("backup boom"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=0.0,
            event_sink=sink,
        )
        with pytest.raises(RuntimeError, match="primary boom"):
            await hedged.chat_completion([{"role": "user", "content": "hi"}])
        assert ("test:fail-primary", "RuntimeError") in sink.failures
        assert ("test:fail-backup", "ValueError") in sink.failures
        assert {
            "provider": "fail-primary",
            "endpoint_id": "test:fail-primary",
            "error_type": "RuntimeError",
            "error": "primary boom",
        } in hedged.failed_attempts
        assert {
            "provider": "fail-backup",
            "endpoint_id": "test:fail-backup",
            "error_type": "ValueError",
            "error": "backup boom",
        } in hedged.failed_attempts
        assert len(hedged.failed_attempts) == 2

    @pytest.mark.asyncio
    async def test_client_leaving_while_the_sleeping_backup_is_stopped_ends_the_request(self):
        """The cancellation comes through as it was sent, and no backup is asked."""
        sink = _ClientLeavesOnFailure("test:primary")
        backup = _make_fake_adapter(provider="backup")
        backup.chat_completion = AsyncMock(return_value={"source": "backup"})
        hedged = HedgedAdapter(
            primary=_make_fake_adapter(provider="primary", chat_error=RuntimeError("down")),
            backup=backup,
            hedge_threshold_sec=3600.0,
            event_sink=sink,
        )

        sink.request = asyncio.create_task(
            hedged.chat_completion([{"role": "user", "content": "hi"}])
        )
        # anyio knows the cancellation of its scope by the message.
        with pytest.raises(asyncio.CancelledError, match="client left"):
            await sink.request

        backup.chat_completion.assert_not_called()


# ===========================================================================
# TestHedgedAdapterStreaming
# ===========================================================================


@pytest.mark.unit
class TestHedgedAdapterStreaming:
    @pytest.mark.asyncio
    async def test_stream_primary_failure_is_recorded_once(self):
        """A failed primary stream leg is reported to endpoint health exactly once."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="fail-primary",
            stream_error=ConnectionError("primary stream failed"),
        )
        backup = _make_fake_adapter(
            provider="good-backup",
            stream_chunks=[
                {"choices": [{"delta": {"content": "backup"}}]},
                "data: [DONE]\n\n",
            ],
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=10.0,
            event_sink=sink,
        )

        chunks = [
            chunk
            async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        ]

        assert any(
            (c.get("delta") or {}).get("content") == "backup"
            for chunk in chunks
            if isinstance(chunk, dict)
            for c in chunk.get("choices") or []
        )
        assert sink.failures == [("test:fail-primary", "ConnectionError")]
        assert sink.successes == ["test:good-backup"]

    @pytest.mark.asyncio
    async def test_stream_backup_failure_is_recorded_once(self):
        """A failed backup stream leg is reported to endpoint health exactly once."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="good-primary",
            stream_chunks=[
                {"choices": [{"delta": {"content": "primary"}}]},
                "data: [DONE]\n\n",
            ],
            stream_delay=0.05,
        )
        backup = _make_fake_adapter(
            provider="fail-backup",
            stream_error=ConnectionError("backup stream failed"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=0.0,
            event_sink=sink,
        )

        chunks = [
            chunk
            async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        ]

        assert any(
            (c.get("delta") or {}).get("content") == "primary"
            for chunk in chunks
            if isinstance(chunk, dict)
            for c in chunk.get("choices") or []
        )
        assert sink.failures == [("test:fail-backup", "ConnectionError")]
        assert sink.successes == ["test:good-primary"]

    @pytest.mark.asyncio
    async def test_stream_backup_winner_releases_capacity_once(self):
        """A streaming backup winner releases its reservation once, at stream end."""
        sink = _FakeEventSink()
        released: list[str] = []
        primary = _make_fake_adapter(
            provider="slow-primary",
            stream_chunks=[],
            stream_delay=1.0,
        )
        backup = _make_fake_adapter(
            provider="fast-backup",
            stream_chunks=[{"choices": [{"delta": {"content": "quick"}}]}],
        )
        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: released.append("backup"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        chunks = [
            chunk
            async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        ]

        assert any(
            (c.get("delta") or {}).get("content") == "quick"
            for chunk in chunks
            if isinstance(chunk, dict)
            for c in chunk.get("choices") or []
        )
        assert released == ["backup"]

    @pytest.mark.asyncio
    async def test_stream_backup_buffer_cap_winner_closed_early_releases_capacity(self):
        """Closing a cap-only backup winner before content releases it once."""
        sink = _FakeEventSink()
        released: list[str] = []
        primary = _make_fake_adapter(provider="slow-primary", stream_delay=1.0)
        padding = "x" * (hedging_module._STREAM_RACE_BUFFER_MAX_BYTES + 1)
        backup = _make_fake_adapter(
            provider="fast-backup",
            endpoint_id="test:backup",
            stream_chunks=[
                {"choices": [{"delta": {"role": "assistant", "padding": padding}}]},
            ],
        )
        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: released.append("backup"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        await stream.__anext__()  # routing metadata
        await stream.__anext__()  # cap-winning pre-content buffer
        assert released == []

        await stream.aclose()
        assert released == ["backup"]

    @pytest.mark.asyncio
    async def test_stream_race_1mb_cap_cjk_below_cap_waits_for_content_winner(self):
        """100 role-only CJK chunks (731,700 B < 1 MB) must not trip the hedge buffer cap."""
        sink = _FakeEventSink()
        released: list[str] = []
        primary_gate = asyncio.Event()
        backup_prelude_done = asyncio.Event()

        primary = _make_fake_adapter(provider="primary", endpoint_id="test:primary")

        async def _primary_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            await primary_gate.wait()
            yield {"choices": [{"delta": {"content": "from-primary"}}]}
            yield "data: [DONE]\n\n"

        primary.stream_chat_completion = _primary_stream

        backup = _make_fake_adapter(provider="backup", endpoint_id="test:backup")

        async def _backup_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            for _ in range(100):
                yield {
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"role": "assistant"}}],
                    "padding": "中" * 1200,
                }
            backup_prelude_done.set()
            await asyncio.sleep(10.0)
            yield {"choices": [{"delta": {"content": "from-backup"}}]}

        backup.stream_chat_completion = _backup_stream
        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: released.append("backup"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        async def _release_primary_after_prelude() -> None:
            await asyncio.wait_for(backup_prelude_done.wait(), timeout=5.0)
            await asyncio.sleep(0.05)
            primary_gate.set()

        releaser = asyncio.create_task(_release_primary_after_prelude())
        chunks = [
            chunk
            async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        ]
        await releaser
        if hedged._stream_backup_cleanup_task is not None:
            await hedged._stream_backup_cleanup_task

        content = "".join(
            (c.get("delta") or {}).get("content", "")
            for chunk in chunks
            if isinstance(chunk, dict)
            for c in chunk.get("choices") or []
        )
        assert content == "from-primary"
        assert released == ["backup"]

    @pytest.mark.asyncio
    async def test_stream_race_1mb_cap_ascii_quotes_above_cap_commits_backup(self):
        """100 role-only ASCII-quote chunks (1,211,700 B >= 1 MB) must trip the hedge buffer cap.

        Backup blocks before emitting content while primary emits content right
        after backup's prelude finishes, so backup can win *only* by tripping
        the 1 MB pre-content buffer cap during its prelude (not by content).
        """
        sink = _FakeEventSink()
        released: list[str] = []
        primary_gate = asyncio.Event()
        backup_gate = asyncio.Event()
        backup_prelude_done = asyncio.Event()

        primary = _make_fake_adapter(provider="primary", endpoint_id="test:primary")

        async def _primary_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            await primary_gate.wait()
            yield {"choices": [{"delta": {"content": "from-primary"}}]}
            yield "data: [DONE]\n\n"

        primary.stream_chat_completion = _primary_stream
        backup = _make_fake_adapter(provider="fast-backup", endpoint_id="test:backup")

        async def _backup_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            for _ in range(100):
                yield {
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"role": "assistant"}}],
                    "padding": '"' * 6000,
                }
            backup_prelude_done.set()
            await backup_gate.wait()
            yield {"choices": [{"delta": {"content": "from-backup"}}]}
            yield "data: [DONE]\n\n"

        backup.stream_chat_completion = _backup_stream
        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: released.append("backup"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        async def _release_primary_if_backup_did_not_commit() -> None:
            await asyncio.wait_for(backup_prelude_done.wait(), timeout=5.0)
            primary_gate.set()

        releaser = asyncio.create_task(_release_primary_if_backup_did_not_commit())
        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        try:
            # First frame is routing metadata; second must be a cap-flushed
            # pre-content frame arriving *before* backup_gate allows content.
            first = await asyncio.wait_for(stream.__anext__(), timeout=5.0)
            second = await asyncio.wait_for(stream.__anext__(), timeout=5.0)
            assert isinstance(second, dict) and "padding" in second, (
                "backup must commit via pre-content buffer cap before any content arrives"
            )
            backup_gate.set()
            rest = [chunk async for chunk in stream]
        finally:
            backup_gate.set()
            primary_gate.set()
            releaser.cancel()
            await asyncio.gather(releaser, return_exceptions=True)

        chunks = [first, second, *rest]
        content = "".join(
            (c.get("delta") or {}).get("content", "")
            for chunk in chunks
            if isinstance(chunk, dict)
            for c in chunk.get("choices") or []
        )
        assert content == "from-backup"
        assert released == ["backup"]

    @pytest.mark.asyncio
    async def test_stream_losing_backup_releases_after_cancellation_finishes(self):
        """A losing backup keeps its reservation until its stream is closed."""
        sink = _FakeEventSink()
        backup_started = asyncio.Event()
        backup_cancelled = asyncio.Event()
        release_saw_cancellation: list[bool] = []

        primary = _make_fake_adapter(provider="primary")

        async def _primary_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            await backup_started.wait()
            yield {"choices": [{"delta": {"content": "primary"}}]}

        primary.stream_chat_completion = _primary_stream
        backup = _make_fake_adapter(provider="backup")

        async def _backup_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            backup_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                backup_cancelled.set()
            if False:
                yield "unreachable"

        backup.stream_chat_completion = _backup_stream
        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: release_saw_cancellation.append(backup_cancelled.is_set()),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        first = await asyncio.wait_for(stream.__anext__(), timeout=0.2)
        assert isinstance(first, dict) and first["choices"][0]["delta"]["content"] == "primary"
        cleanup_task = hedged._stream_backup_cleanup_task
        assert cleanup_task is not None
        await cleanup_task
        assert backup_cancelled.is_set()
        assert release_saw_cancellation == [True]

        await stream.aclose()
        assert release_saw_cancellation == [True]

    @pytest.mark.asyncio
    async def test_stream_losing_backup_releases_capacity_when_close_is_cancelled(self):
        """A loser-local close cancellation cannot abort the winning stream."""
        sink = _FakeEventSink()
        backup_started = asyncio.Event()
        release_calls: list[str] = []
        close_calls: list[str] = []

        class _CloseRaisesCancelled:
            async def __anext__(self) -> str:
                backup_started.set()
                await asyncio.Event().wait()
                raise AssertionError("backup stream unexpectedly produced output")

            def __aiter__(self):
                return self

            async def aclose(self) -> None:
                close_calls.append("backup")
                raise asyncio.CancelledError

        backup_stream = _CloseRaisesCancelled()
        primary = _make_fake_adapter(provider="primary")

        async def _primary_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            await backup_started.wait()
            yield {"choices": [{"delta": {"content": "primary"}}]}

        primary.stream_chat_completion = _primary_stream
        backup = _make_fake_adapter(provider="backup")
        backup.stream_chat_completion = lambda *args, **kwargs: backup_stream

        def _release_backup() -> None:
            release_calls.append("backup")

        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=_release_backup,
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        first = await stream.__anext__()

        assert isinstance(first, dict) and first["choices"][0]["delta"]["content"] == "primary"
        cleanup_task = hedged._stream_backup_cleanup_task
        assert cleanup_task is not None
        await cleanup_task
        assert sink.successes == ["test:primary"]
        assert release_calls == ["backup"]

        # The outer stream cleanup may attempt to close the loser again, but
        # the dispatch release remains one-shot.
        with contextlib.suppress(asyncio.CancelledError):
            await stream.aclose()
        assert release_calls == ["backup"]
        assert len(close_calls) >= 1

    @pytest.mark.asyncio
    async def test_stream_losing_backup_cleanup_cancellation_releases_capacity(self):
        """Canceling detached loser cleanup still releases its reservation."""
        sink = _FakeEventSink()
        backup_started = asyncio.Event()
        close_started = asyncio.Event()
        release_calls: list[str] = []
        close_calls: list[str] = []

        class _CloseBlocksUntilCancelled:
            async def __anext__(self) -> str:
                backup_started.set()
                await asyncio.Event().wait()
                raise AssertionError("backup stream unexpectedly produced output")

            def __aiter__(self):
                return self

            async def aclose(self) -> None:
                close_calls.append("backup")
                if len(close_calls) > 1:
                    return
                close_started.set()
                await asyncio.Event().wait()

        backup_stream = _CloseBlocksUntilCancelled()
        primary = _make_fake_adapter(provider="primary")

        async def _primary_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            await backup_started.wait()
            yield {"choices": [{"delta": {"content": "primary"}}]}

        primary.stream_chat_completion = _primary_stream
        backup = _make_fake_adapter(provider="backup")
        backup.stream_chat_completion = lambda *args, **kwargs: backup_stream

        def _release_backup() -> None:
            release_calls.append("backup")

        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=_release_backup,
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        first = await stream.__anext__()
        assert isinstance(first, dict) and first["choices"][0]["delta"]["content"] == "primary"
        await close_started.wait()

        cleanup_task = hedged._stream_backup_cleanup_task
        assert cleanup_task is not None
        cleanup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cleanup_task

        assert release_calls == ["backup"]

        with contextlib.suppress(asyncio.CancelledError):
            await stream.aclose()
        assert release_calls == ["backup"]
        assert close_calls == ["backup"]

    @pytest.mark.asyncio
    async def test_stream_primary_winner_does_not_wait_for_loser_cleanup(self):
        """A slow loser cleanup cannot delay the primary's first output."""
        sink = _FakeEventSink()
        backup_started = asyncio.Event()
        cleanup_started = asyncio.Event()
        allow_cleanup = asyncio.Event()
        release_calls: list[str] = []
        primary = _make_fake_adapter(provider="primary")

        async def _primary_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            await backup_started.wait()
            yield {"choices": [{"delta": {"content": "primary"}}]}

        primary.stream_chat_completion = _primary_stream
        backup = _make_fake_adapter(provider="backup")

        async def _backup_stream(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            backup_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await allow_cleanup.wait()
            if False:
                yield "unreachable"

        backup.stream_chat_completion = _backup_stream
        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: release_calls.append("backup"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        # The backup's cleanup is held until allow_cleanup is set. A primary that
        # waits for it has no output within the race's loop turns, even with a
        # time limit, unless the limit is shorter than the turns themselves (see
        # _within_loop_turns). The output is awaited in a task of its own, never
        # cancelled: a race cancelled after the backup started waits for that
        # leg to stop -- here, for the held cleanup -- and the test would wait
        # on its own gate.
        first_output = asyncio.create_task(stream.__anext__())
        try:
            assert await _within_loop_turns(first_output.done), (
                "the primary's first output did not arrive within the race's loop turns"
                " while the backup's cleanup was held"
            )
            result_chunk = first_output.result()
            assert (
                isinstance(result_chunk, dict)
                and result_chunk["choices"][0]["delta"]["content"] == "primary"
            )
            assert await _within_loop_turns(cleanup_started.is_set), (
                "the losing backup was not cancelled within the race's loop turns"
            )
            assert release_calls == []
        finally:
            # Open the gate however the checks went: a teardown that cancels the
            # stream would otherwise wait on it, with no timeout once a test fails.
            allow_cleanup.set()

        cleanup_task = hedged._stream_backup_cleanup_task
        assert cleanup_task is not None
        await cleanup_task
        assert release_calls == ["backup"]
        await stream.aclose()

    @pytest.mark.asyncio
    async def test_stream_backup_releases_when_outer_generator_close_is_cancelled(
        self, monkeypatch
    ):
        """Outer cleanup releases the backup even when generator close is cancelled."""
        sink = _FakeEventSink()
        release_calls: list[str] = []
        primary = _make_fake_adapter(provider="primary")
        backup = _make_fake_adapter(provider="backup")

        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: release_calls.append("backup"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=sink,
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
        )

        async def _empty_backup() -> AsyncGenerator[str, None]:
            if False:
                yield ""

        async def _race_raises(*args: Any, **kwargs: Any) -> Any:
            hedged._stream_backup_dispatch = dispatch
            hedged._stream_backup_gen = _empty_backup()
            raise RuntimeError("race failed")

        async def _close_raises_cancelled(gen: AsyncGenerator[Any, None], **_: Any) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(hedged, "_race_streams", _race_raises)
        monkeypatch.setattr(hedging_module, "_safe_aclose", _close_raises_cancelled)

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        with pytest.raises(asyncio.CancelledError):
            await stream.__anext__()

        assert release_calls == ["backup"]
        assert hedged._stream_backup_released is True

    @pytest.mark.asyncio
    async def test_primary_tiebreaker(self):
        """If both produce content in the same batch, primary wins."""
        sink = _FakeEventSink()
        # Both produce content immediately with no delay.
        primary = _make_fake_adapter(
            provider="primary",
            endpoint_id="test:primary",
            stream_chunks=[
                {"choices": [{"delta": {"content": "p-content"}}]},
            ],
            stream_delay=0.0,
        )
        backup = _make_fake_adapter(
            provider="backup",
            endpoint_id="test:backup",
            stream_chunks=[
                {"choices": [{"delta": {"content": "b-content"}}]},
            ],
            stream_delay=0.0,
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=0.0,  # Start both immediately
            event_sink=sink,
        )
        chunks = []
        async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}]):
            chunks.append(chunk)

        # Primary should win the tiebreak.
        assert any(
            (c.get("delta") or {}).get("content") == "p-content"
            for chunk in chunks
            if isinstance(chunk, dict)
            for c in chunk.get("choices") or []
        )
        assert "test:primary" in sink.successes
        assert "test:primary" in hedged.leg_first_content_ttft_ms
        assert hedged.leg_first_content_ttft_ms["test:primary"] >= 0.0

    @pytest.mark.asyncio
    async def test_pre_content_chunks_forwarded(self):
        """Role-only delta chunks (pre-content) are included in output."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="primary",
            stream_chunks=[
                {"choices": [{"delta": {"role": "assistant"}}]},
                {"choices": [{"delta": {"content": "hello"}}]},
                "data: [DONE]\n\n",
            ],
            stream_delay=0.0,
        )
        backup = _make_fake_adapter(provider="backup", stream_delay=1.0)
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=10.0,
            event_sink=sink,
        )
        chunks = []
        async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}]):
            chunks.append(chunk)

        # Should see at least role chunk + content chunk + DONE.
        assert len(chunks) >= 2
        assert isinstance(chunks[0], dict) and "role" in chunks[0]["choices"][0]["delta"]

    @pytest.mark.asyncio
    async def test_an_empty_primary_finishes_without_waiting_for_the_checkpoint(self):
        """No backup can start once the primary is done, so nothing is left to wait for."""
        sink = _FakeEventSink()
        finish = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        hedged = HedgedAdapter(
            primary=_make_fake_adapter(provider="primary", stream_chunks=[finish]),
            backup=_make_fake_adapter(provider="backup"),
            hedge_threshold_sec=3600.0,
            event_sink=sink,
        )

        async def _consume() -> list[Any]:
            messages = [{"role": "user", "content": "hi"}]
            return [chunk async for chunk in hedged.stream_chat_completion(messages)]

        task = asyncio.create_task(_consume())
        try:
            assert await _within_loop_turns(task.done)
            assert task.result() == [finish]
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        assert sink.successes == ["test:primary"]
        assert not hedged.backup_won

    @pytest.mark.asyncio
    async def test_cleanup_on_cancellation(self):
        """HedgedAdapter cleans up when the caller cancels."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="primary",
            stream_chunks=[
                {"choices": [{"delta": {"content": "slow"}}]},
            ],
            stream_delay=5.0,
        )
        backup = _make_fake_adapter(
            provider="backup",
            stream_chunks=[
                {"choices": [{"delta": {"content": "slow"}}]},
            ],
            stream_delay=5.0,
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=0.01,
            event_sink=sink,
        )

        async def _consume() -> list[Any]:
            chunks: list[Any] = []
            async for chunk in hedged.stream_chat_completion([{"role": "user", "content": "hi"}]):
                chunks.append(chunk)
            return chunks

        task = asyncio.ensure_future(_consume())
        await asyncio.sleep(0.05)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert sink.failures == []

    @pytest.mark.asyncio
    async def test_client_leaving_as_the_primary_fails_leaves_no_unread_error(self):
        """The race never sees that failure; asyncio must not report it as never retrieved."""
        reports: list[str] = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: reports.append(context["message"])
        )

        async def _leave_as_the_primary_fails() -> None:
            async def _stream(*args: Any, **kwargs: Any) -> AsyncGenerator[Any, None]:
                request.cancel("client left")
                raise ConnectionError("down")
                yield "unreachable"

            primary = _make_fake_adapter(provider="primary")
            primary.stream_chat_completion = _stream
            hedged = HedgedAdapter(
                primary=primary,
                backup=_make_fake_adapter(provider="backup"),
                hedge_threshold_sec=3600.0,
                event_sink=_FakeEventSink(),
            )
            stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
            request = asyncio.create_task(anext(stream))
            with pytest.raises(asyncio.CancelledError, match="client left"):
                await request

        await _leave_as_the_primary_fails()
        await asyncio.sleep(0)  # Until then the loop holds the request that woke this task.
        gc.collect()

        assert reports == []

    @pytest.mark.asyncio
    async def test_client_leaving_after_both_legs_failed_ends_the_request(self):
        """The race still stops its timer then; the primary's error must not take over."""
        sink = _ClientLeavesOnFailure("test:backup")
        hedged = HedgedAdapter(
            primary=_make_fake_adapter(provider="primary", stream_error=ConnectionError("down")),
            backup=_make_fake_adapter(provider="backup", stream_error=ConnectionError("down")),
            hedge_threshold_sec=3600.0,
            event_sink=sink,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        sink.request = asyncio.create_task(anext(stream))
        with pytest.raises(asyncio.CancelledError, match="client left"):
            await sink.request

        assert [endpoint_id for endpoint_id, _ in sink.failures] == ["test:primary", "test:backup"]

    @pytest.mark.asyncio
    async def test_client_leaving_while_the_deadline_stops_both_legs_ends_the_request(self):
        """It cuts a closing leg short, and is raised once both have stopped and are released."""
        events: list[str] = []

        def _silent(name: str, closing: Callable[[], Any]) -> Any:
            async def _stream(*args: Any, **kwargs: Any) -> AsyncGenerator[Any, None]:
                try:
                    await asyncio.Event().wait()
                finally:
                    request.cancel("client left")
                    try:
                        await closing()
                    finally:
                        events.append(f"{name} stopped")
                yield "unreachable"

            return _stream

        primary = _make_fake_adapter(provider="primary")
        primary.stream_chat_completion = _silent("primary", closing=asyncio.Event().wait)
        backup = _make_fake_adapter(provider="backup")
        backup.stream_chat_completion = _silent("backup", closing=lambda: asyncio.sleep(0))
        dispatch = CheckpointBackupDispatch(
            backup=backup,
            elapsed_sec=0.0,
            release=lambda: events.append("backup released"),
        )
        hedged = HedgedAdapter(
            primary=primary,
            event_sink=_FakeEventSink(),
            hedge_checkpoints_sec=(0.0,),
            checkpoint_backup_selector=lambda _elapsed, _timestamp: dispatch,
            stream_race_deadline_sec=0.01,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        request = asyncio.create_task(anext(stream))
        with pytest.raises(asyncio.CancelledError, match="client left"):
            async with asyncio.timeout(5):
                await request

        assert events == ["backup stopped", "primary stopped", "backup released"]


# ===========================================================================
# TestRouterHedgeMode
# ===========================================================================


def _make_router_with_two_api(
    config: RouteWiseConfig | None = None,
    health_registry: EndpointHealthRegistry | None = None,
) -> tuple[Any, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with two S_A adapters (no S_Q)."""
    from routing.routewise.router import RouteWiseRouter

    if config is None:
        config = RouteWiseConfig()

    api_a = MagicMock()
    api_a.config = _make_model_config(provider="provider-a", endpoint_id="test-model:api-a")
    api_a.config.pricing = {"prompt": "3.0", "completion": "15.0"}
    api_a.config.provider_type = "on_demand"

    api_b = MagicMock()
    api_b.config = _make_model_config(provider="provider-b", endpoint_id="test-model:api-b")
    api_b.config.pricing = {"prompt": "4.0", "completion": "20.0"}
    api_b.config.provider_type = "on_demand"

    route_table = _StaticRouteTable()
    route_table.add("test-model", [(api_a, 0.5), (api_b, 0.5)])
    router = RouteWiseRouter(
        route_table=route_table,
        config=config,
        health_registry=health_registry,
    )
    return router, api_a, api_b


def _make_router_with_api_and_concurrency(
    config: RouteWiseConfig,
) -> tuple[Any, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with one S_A and one S_C adapter."""
    from routing.routewise.router import RouteWiseRouter

    api = MagicMock()
    api.config = _make_model_config(provider="provider-a", endpoint_id="test-model:api-a")
    api.config.pricing = {"prompt": "3.0", "completion": "15.0"}
    api.config.provider_type = "on_demand"

    concurrency = MagicMock()
    concurrency.config = _make_model_config(
        provider="provider-b",
        endpoint_id="test-model:concurrency-b",
    )
    concurrency.config.pricing = {"prompt": "0.0", "completion": "0.0"}
    concurrency.config.provider_type = "concurrency"
    concurrency.config.concurrency = {"limit": 1}

    route_table = _StaticRouteTable()
    route_table.add("test-model", [(api, 0.5), (concurrency, 0.5)])
    router = RouteWiseRouter(route_table=route_table, config=config)
    return router, api, concurrency


def _make_router_with_api_quota_and_api(
    config: RouteWiseConfig,
    quota_limit: int = 10,
) -> tuple[Any, MagicMock, MagicMock, MagicMock]:
    """Build a RouteWiseRouter with API primary plus S_Q and S_A backups."""
    from routing.routewise.router import RouteWiseRouter

    api_primary = MagicMock()
    api_primary.config = _make_model_config(
        provider="provider-a",
        endpoint_id="test-model:api-a",
    )
    api_primary.config.pricing = {"prompt": "3.0", "completion": "15.0"}
    api_primary.config.provider_type = "on_demand"

    quota = MagicMock()
    quota.config = _make_model_config(
        provider="provider-q",
        endpoint_id="test-model:quota-q",
    )
    quota.config.pricing = {"prompt": "0.0", "completion": "0.0"}
    quota.config.provider_type = "quota"
    quota.config.quota = {"limit": quota_limit}
    quota.config.quota_source = {
        "provider": "stub",
        "usage_label": "Daily requests",
        "unit": "requests",
    }

    api_backup = MagicMock()
    api_backup.config = _make_model_config(
        provider="provider-c",
        endpoint_id="test-model:api-c",
    )
    api_backup.config.pricing = {"prompt": "4.0", "completion": "20.0"}
    api_backup.config.provider_type = "on_demand"

    route_table = _StaticRouteTable()
    route_table.add("test-model", [(api_primary, 0.4), (quota, 0.3), (api_backup, 0.3)])
    router = RouteWiseRouter(route_table=route_table, config=config)
    _seed_quota_snapshots(router)
    return router, api_primary, quota, api_backup


@pytest.mark.unit
class TestRouterHedgeMode:
    def test_probability_target_request_keeps_decision_time_slo(self, monkeypatch):
        """An in-flight hedge must not mix a new runtime SLO into its old schedule."""
        config = RouteWiseConfig(
            budget_alpha=0.0,
            latency_slo_sec=3.0,
            latency_hedge_mode="probability_target",
        )
        router, _api_a, _api_b = _make_router_with_two_api(config)

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 3500.0)
        router._latency_profiles["test-model:api-b"].record(now, 200.0)

        seen_slo_ms: list[float] = []
        original = router_module.combined_success_probability

        def _record_slo(*args, slo_ms, **kwargs):
            seen_slo_ms.append(slo_ms)
            return original(*args, slo_ms=slo_ms, **kwargs)

        monkeypatch.setattr(router_module, "combined_success_probability", _record_slo)
        decision = router._select_decision("test-model", {"prompt_tokens": 1000})
        assert decision is not None
        assert isinstance(decision.adapter, HedgedAdapter)

        try:
            router.apply_runtime_overrides(latency_slo_sec=6.0)
            decision.adapter._start_backup_at(decision.adapter.hedge_checkpoints_sec[0])
        finally:
            decision.release()

        assert seen_slo_ms
        assert set(seen_slo_ms) == {3000.0}

    @pytest.mark.asyncio
    async def test_probability_target_mode_dispatches_backup_and_updates_metadata(self):
        """Probability-target hedging dispatches the backup and records the winner."""
        config = RouteWiseConfig(
            budget_alpha=0.0,
            latency_slo_sec=0.04,
            latency_hedge_mode="probability_target",
        )
        router, api_a, api_b = _make_router_with_two_api(config)

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 100.0)
        router._latency_profiles["test-model:api-b"].record(now, 1.0)

        async def _slow_primary(messages, **params):
            await asyncio.sleep(0.2)
            return {"choices": [{"message": {"content": "primary"}}], "source": "primary"}

        async def _fast_backup(messages, **params):
            return {"choices": [{"message": {"content": "backup"}}], "source": "backup"}

        api_a.chat_completion = _slow_primary
        api_b.chat_completion = _fast_backup

        resp = await router.chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
        )

        assert resp["source"] == "backup"
        assert resp["_routing"]["endpoint_id"] == "test-model:api-b"
        assert resp["_routing"]["pricing"] == {"prompt": "4.0", "completion": "20.0"}
        routewise = resp["_routing"]["routewise"]
        assert routewise["hedged"] is True
        assert routewise["hedge_triggered"] is True
        assert routewise["backup_won"] is True
        assert routewise["hedge_winner"] == "backup"
        assert routewise["backup_provider"] == "test-model:api-b"
        assert routewise["hedge_algorithm"] == "probability_target"
        assert routewise["hedge_schedule"] == "slo_relative_checkpoints"
        assert routewise["primary_routing_estimated_cost_usd"] is not None
        assert routewise["backup_routing_estimated_cost_usd"] is not None
        assert routewise["routing_estimated_cost_usd"] == pytest.approx(
            routewise["primary_routing_estimated_cost_usd"]
            + routewise["backup_routing_estimated_cost_usd"]
        )

    @pytest.mark.asyncio
    async def test_probability_target_primary_failure_surfaces_failed_attempt(self, monkeypatch):
        """A hidden hedged primary failure must feed the normal observation path."""
        config = RouteWiseConfig(
            budget_alpha=0.0,
            # Long enough for a busy machine: a backup that could miss the limit is not sent.
            latency_slo_sec=30.0,
            latency_hedge_mode="probability_target",
        )
        health_registry = EndpointHealthRegistry()
        router, api_a, api_b = _make_router_with_two_api(
            config,
            health_registry=health_registry,
        )
        record_success = MagicMock(wraps=health_registry.record_success)
        record_failure = MagicMock(wraps=health_registry.record_failure)
        monkeypatch.setattr(health_registry, "record_success", record_success)
        monkeypatch.setattr(health_registry, "record_failure", record_failure)

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 100.0)
        router._latency_profiles["test-model:api-b"].record(now, 1.0)

        async def _failed_primary(messages, **params):
            raise RuntimeError("primary failed")

        async def _fast_backup(messages, **params):
            return {"choices": [{"message": {"content": "backup"}}], "source": "backup"}

        api_a.chat_completion = _failed_primary
        api_b.chat_completion = _fast_backup

        resp = await router.chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
        )

        assert resp["source"] == "backup"
        assert resp["_routing"]["failed_attempts"] == [
            {
                "provider": "provider-a",
                "endpoint_id": "test-model:api-a",
                "error_type": "RuntimeError",
                "error": "primary failed",
            }
        ]
        assert (
            resp["_routing"]["routewise"]["failed_attempts"] == resp["_routing"]["failed_attempts"]
        )
        assert record_success.call_count == 1
        assert record_success.call_args.args == ("test-model:api-b",)
        assert record_failure.call_count == 1
        assert record_failure.call_args.args == ("test-model:api-a",)
        assert record_failure.call_args.kwargs["reason"] == "RuntimeError"

    @pytest.mark.asyncio
    async def test_probability_target_primary_wins_before_dispatch(self):
        """A planned hedge is not recorded as triggered if primary returns first."""
        config = RouteWiseConfig(
            budget_alpha=0.0,
            latency_slo_sec=0.04,
            latency_hedge_mode="probability_target",
        )
        router, api_a, api_b = _make_router_with_two_api(config)

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 100.0)
        router._latency_profiles["test-model:api-b"].record(now, 1.0)

        async def _fast_primary(messages, **params):
            return {"choices": [{"message": {"content": "primary"}}], "source": "primary"}

        async def _fast_backup(messages, **params):
            return {"choices": [{"message": {"content": "backup"}}], "source": "backup"}

        api_a.chat_completion = _fast_primary
        api_b.chat_completion = _fast_backup

        resp = await router.chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
        )

        assert resp["source"] == "primary"
        routewise = resp["_routing"]["routewise"]
        assert routewise["hedged"] is False
        assert routewise["hedge_triggered"] is False
        assert routewise["backup_won"] is False
        assert routewise["backup_provider"] is None

    @pytest.mark.asyncio
    async def test_streaming_primary_400_is_recorded_once_without_health_penalty(
        self,
        monkeypatch,
    ):
        """A hedged primary 400 reaches the registry unchanged and stays exempt.

        It also ends the request: a refusal that describes the request is not
        sent on to a backup, which would only refuse it again.
        """
        config = RouteWiseConfig(
            budget_alpha=0.0,
            latency_slo_sec=0.04,
            latency_hedge_mode="probability_target",
        )
        health_registry = EndpointHealthRegistry()
        router, api_a, api_b = _make_router_with_two_api(
            config,
            health_registry=health_registry,
        )

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 100.0)
        router._latency_profiles["test-model:api-b"].record(now, 1.0)

        primary_endpoint = "test-model:api-a"
        health_registry.ensure(primary_endpoint)
        baseline_availability = health_registry.snapshot()[primary_endpoint]["availability"]
        record_success = MagicMock(wraps=health_registry.record_success)
        record_failure = MagicMock(wraps=health_registry.record_failure)
        monkeypatch.setattr(health_registry, "record_success", record_success)
        monkeypatch.setattr(health_registry, "record_failure", record_failure)

        primary_error = _StatusError(400)

        async def _failed_primary_stream(messages, **params):
            raise primary_error
            yield "data: [DONE]\n\n"

        async def _successful_backup_stream(messages, **params):
            yield {"choices": [{"delta": {"content": "backup"}}]}
            yield "data: [DONE]\n\n"

        api_a.stream_chat_completion = _failed_primary_stream
        api_b.stream_chat_completion = _successful_backup_stream

        chunks = []
        with pytest.raises(_StatusError) as raised:
            async for chunk in router.stream_chat_completion(
                "test-model",
                [{"role": "user", "content": "hi"}],
                request_id="req-stream-primary-400",
            ):
                chunks.append(chunk)

        assert raised.value is primary_error
        assert not any(
            (c.get("delta") or {}).get("content") == "backup"
            for chunk in chunks
            if isinstance(chunk, dict)
            for c in chunk.get("choices") or []
        )
        assert record_success.call_count == 0
        assert record_failure.call_count == 1
        assert record_failure.call_args.args == (primary_endpoint,)
        assert record_failure.call_args.kwargs["reason"] == "_StatusError"
        assert record_failure.call_args.kwargs["exc"] is primary_error
        assert health_registry.snapshot()[primary_endpoint]["availability"] == baseline_availability

    @pytest.mark.asyncio
    async def test_hedge_loser_first_token_warms_backup_profile(self):
        """A dispatched backup that loses after first token feeds the profile."""
        router, api_a, api_b = _make_router_with_two_api(
            RouteWiseConfig(latency_hedge_mode="probability_target")
        )

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 100.0)
        router._latency_profiles["test-model:api-b"].record(now, 200.0)
        before_primary = router._latency_profiles["test-model:api-a"].sample_count(now)
        before_backup = router._latency_profiles["test-model:api-b"].sample_count(now)

        hedged = HedgedAdapter(
            primary=api_a,
            backup=api_b,
            hedge_threshold_sec=0.0,
            event_sink=router._health_registry,
        )
        hedged.hedge_triggered = True
        hedged.leg_first_content_ttft_ms = {
            "test-model:api-a": 10.0,
            "test-model:api-b": 20.0,
        }

        router._record_hedge_explorer_samples(hedged)

        after = time.time()
        assert router._latency_profiles["test-model:api-a"].sample_count(after) == before_primary
        assert router._latency_profiles["test-model:api-b"].sample_count(after) == before_backup + 1
        assert "test-model:api-b" in router._latency_history_priors_ms

    @pytest.mark.asyncio
    async def test_probability_target_can_dispatch_concurrency_backup(self, monkeypatch):
        """Backup selection is not restricted to on-demand providers."""
        config = RouteWiseConfig(
            budget_alpha=1.0,
            latency_slo_sec=0.04,
            latency_hedge_mode="probability_target",
        )
        router, api, concurrency = _make_router_with_api_and_concurrency(config)

        def _force_api_primary(candidates, solution):
            return next(c for c in candidates if c.endpoint_id == "test-model:api-a")

        router._sample_solution = _force_api_primary

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 100.0)
        router._latency_profiles["test-model:concurrency-b"].record(now, 1.0)

        async def _slow_primary(messages, **params):
            await asyncio.sleep(0.2)
            return {"choices": [{"message": {"content": "primary"}}], "source": "primary"}

        slots_held = []

        async def _fast_backup(messages, **params):
            slots_held.append(_conc_pool(router).active)
            return {"choices": [{"message": {"content": "backup"}}], "source": "backup"}

        api.chat_completion = _slow_primary
        concurrency.chat_completion = _fast_backup
        pool = _conc_pool(router)
        acquire = MagicMock(wraps=pool.try_acquire)
        monkeypatch.setattr(pool, "try_acquire", acquire)

        resp = await router.chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
        )

        assert resp["source"] == "backup"
        assert len(router.concurrency_pools) == 1
        assert _conc_pool(router).active == 0
        assert acquire.call_count == 1
        routewise = resp["_routing"]["routewise"]
        assert routewise["backup_provider"] == "test-model:concurrency-b"
        assert routewise["backup_provider_type"] == "concurrency"
        assert routewise["backup_won"] is True

    @pytest.mark.asyncio
    async def test_probability_target_reselects_backup_at_checkpoint(self):
        """Checkpoint hedging re-evaluates current state instead of using a stale backup."""
        config = RouteWiseConfig(
            budget_alpha=1.0,
            latency_slo_sec=0.04,
            latency_hedge_mode="probability_target",
        )
        router, api_primary, quota, api_backup = _make_router_with_api_quota_and_api(
            config, quota_limit=1
        )
        _warm_envelope(router)

        def _force_api_primary(candidates, solution):
            return next(c for c in candidates if c.endpoint_id == "test-model:api-a")

        router._sample_solution = _force_api_primary

        now = time.time()
        router._latency_profiles["test-model:api-a"].record(now, 100.0)
        router._latency_profiles["test-model:quota-q"].record(now, 1.0)
        router._latency_profiles["test-model:api-c"].record(now, 1.0)

        async def _slow_primary(messages, **params):
            _quota_pool(router).consume()
            await asyncio.sleep(0.2)
            return {"choices": [{"message": {"content": "primary"}}], "source": "primary"}

        async def _quota_should_not_run(messages, **params):
            raise AssertionError("stale quota backup should not dispatch")

        async def _fast_api_backup(messages, **params):
            return {"choices": [{"message": {"content": "backup"}}], "source": "api-c"}

        api_primary.chat_completion = _slow_primary
        quota.chat_completion = _quota_should_not_run
        api_backup.chat_completion = _fast_api_backup

        resp = await router.chat_completion(
            "test-model",
            [{"role": "user", "content": "hi"}],
        )

        assert resp["source"] == "api-c"
        routewise = resp["_routing"]["routewise"]
        assert routewise["backup_provider"] == "test-model:api-c"
        assert routewise["backup_provider_type"] == "on_demand"
        assert routewise["backup_won"] is True


# ===========================================================================
# TestHedgeOutcomeRecorder
# ===========================================================================


# ===========================================================================
# TestWinnerAttribution
# ===========================================================================


# ===========================================================================
# TestToolCallsWinnerDetection
# ===========================================================================


@pytest.mark.unit
class TestToolCallsWinnerDetection:
    """Verify content detection handles tool_calls and reasoning_content."""

    @pytest.mark.asyncio
    async def test_reasoning_content_resolves_race_before_visible_content(self):
        """The race should return on reasoning_content without waiting for visible content."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(provider="reasoning-primary")

        async def _reasoning_then_hang(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            yield {"choices": [{"delta": {"reasoning_content": "thinking..."}}]}
            await asyncio.Event().wait()

        primary.stream_chat_completion = _reasoning_then_hang
        backup = _make_fake_adapter(provider="backup", stream_delay=10.0)
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=10.0,
            event_sink=sink,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "think"}])
        try:
            first_chunk = await asyncio.wait_for(stream.__anext__(), timeout=0.2)
        finally:
            await stream.aclose()

        assert (
            isinstance(first_chunk, dict)
            and "thinking" in first_chunk["choices"][0]["delta"]["reasoning_content"]
        )
        assert "test:reasoning-primary" in sink.successes

    @pytest.mark.asyncio
    async def test_stream_race_buffer_cap_resolves_pre_content_stream(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A stream that keeps emitting pre-content chunks cannot grow the race buffer forever."""
        monkeypatch.setattr(hedging_module, "_STREAM_RACE_BUFFER_MAX_BYTES", 120)
        sink = _FakeEventSink()
        primary = _make_fake_adapter(provider="pre-content-primary")

        async def _pre_content_then_hang(
            *args: Any, **kwargs: Any
        ) -> AsyncGenerator[dict[str, Any] | str, None]:
            for _ in range(3):
                yield {"choices": [{"delta": {"role": "assistant"}}]}
            await asyncio.Event().wait()

        primary.stream_chat_completion = _pre_content_then_hang
        backup = _make_fake_adapter(provider="backup", stream_delay=10.0)
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=10.0,
            event_sink=sink,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
        try:
            buffered_chunks = [
                await asyncio.wait_for(stream.__anext__(), timeout=0.2) for _ in range(3)
            ]
        finally:
            await stream.aclose()

        assert len(buffered_chunks) == 3
        assert all(
            isinstance(chunk, dict) and chunk["choices"][0]["delta"]["role"] == "assistant"
            for chunk in buffered_chunks
        )
        assert "test:pre-content-primary" in sink.successes

    @pytest.mark.asyncio
    async def test_stream_race_deadline_fails_no_yield_stream(self):
        """A stream hidden by a processor cannot keep the race pending forever."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(provider="hidden-think-primary")

        async def _hidden_think_never_yields(
            *args: Any,
            **kwargs: Any,
        ) -> AsyncGenerator[str, None]:
            await asyncio.Event().wait()
            yield "data: [DONE]\n\n"

        primary.stream_chat_completion = _hidden_think_never_yields
        backup = _make_fake_adapter(provider="backup", stream_delay=10.0)
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=10.0,
            event_sink=sink,
            stream_race_deadline_sec=0.01,
        )

        stream = hedged.stream_chat_completion([{"role": "user", "content": "think"}])
        try:
            with pytest.raises(HedgeStreamRaceTimeout):
                await asyncio.wait_for(stream.__anext__(), timeout=0.2)
        finally:
            await stream.aclose()

        # The leg's failed attempt is recorded, but the deadline is the
        # gateway's own and is not charged to the endpoint's breaker.
        assert [attempt["endpoint_id"] for attempt in hedged.failed_attempts] == [
            "test:hidden-think-primary"
        ]
        assert sink.failures == []


# ===========================================================================
# TestNonStreamingFailFastBackup
# ===========================================================================


@pytest.mark.unit
class TestNonStreamingFailFastBackup:
    """Verify primary failure triggers immediate backup (no h* delay)."""

    @pytest.mark.asyncio
    async def test_primary_fail_does_not_wait_h_star(self):
        """When primary fails, backup runs immediately, not after h* seconds."""
        sink = _FakeEventSink()
        primary = _make_fake_adapter(
            provider="fail-primary",
            chat_error=RuntimeError("primary failed"),
        )
        backup = _make_fake_adapter(
            provider="good-backup",
            chat_delay=0.0,
            chat_result={"source": "backup"},
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=60.0,  # Very long delay
            event_sink=sink,
        )
        import time as _time

        start = _time.monotonic()
        result = await hedged.chat_completion([{"role": "user", "content": "hi"}])
        elapsed = _time.monotonic() - start

        assert result["source"] == "backup"
        # Must not wait 60s for backup; should complete in well under 1s.
        assert elapsed < 2.0, f"Expected fast failover, took {elapsed:.2f}s"
        assert ("test:fail-primary", "RuntimeError") in sink.failures
        assert "test:good-backup" in sink.successes
        # Config should be swapped to backup (winner attribution).
        assert hedged.config.provider == "good-backup"


# ===========================================================================
# TestStreamingReqCtxUpdate
# ===========================================================================


# ===========================================================================
# TestStreamingDispatchRecord
# ===========================================================================

#: Each leg's adapter streams these: an SSE chunk is yielded, anything else
#: called (and awaited) -- the reports a real adapter makes as it reads.
_Step = Any


def _reporting_adapter(provider: str, steps: list[_Step]) -> MagicMock:
    """A leg that reports to the request's dispatch record as it streams, like a real adapter."""
    adapter = _make_fake_adapter(provider=provider)

    async def _stream(*_args: Any, **_kwargs: Any) -> AsyncGenerator[dict[str, Any] | str, None]:
        for step in steps:
            if isinstance(step, dict | str):
                yield step
            else:
                result = step()
                if inspect.isawaitable(result):
                    await result

    adapter.stream_chat_completion = _stream
    return adapter


def _content(text: str) -> dict[str, Any]:
    return {"choices": [{"delta": {"content": text}}]}


def _hang() -> Any:
    """Still generating: the client leaves first."""
    return asyncio.Event().wait()


@pytest.mark.unit
class TestStreamingDispatchRecord:
    """A stream the client cuts off is billed for the leg it relays (``dispatch_watch``).

    Each leg's reports are its own, whatever task reads it, and once the race
    is decided the loser's are forgotten: never its usage billed in place of
    the winner's floor, nor its floor on the winner's answer.
    """

    @pytest.mark.asyncio
    async def test_a_cut_after_the_primary_won_bills_none_of_the_backups_reports(self):
        clock = [0.0]
        record = DispatchRecord(clock=lambda: clock[0])
        primary = _reporting_adapter(
            "primary",
            [
                report_sent,
                lambda: asyncio.sleep(0.05),
                _content("first"),
                lambda: report_usage({"prompt_tokens": 900, "completion_tokens": 7}),
                _content("more"),
                _hang,
            ],
        )
        ran: list[str] = []
        backup = _reporting_adapter(
            "backup",
            [
                lambda: ran.append("backup"),
                report_sent,
                lambda: report_usage({"prompt_tokens": 950, "completion_tokens": 1}),
                lambda: report_hidden_reasoning(5000),
                _hang,
            ],
        )
        hedged = HedgedAdapter(
            primary=primary, backup=backup, hedge_threshold_sec=0.01, event_sink=_FakeEventSink()
        )

        with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_RECORD: record}):
            stream = hedged.stream_chat_completion([{"role": "user", "content": "hi"}])
            async for chunk in stream:
                if isinstance(chunk, dict) and any(
                    (c.get("delta") or {}).get("content") == "more"
                    for c in chunk.get("choices") or []
                ):
                    break
            clock[0] = 3600.0
            usage, floor = record.reported_usage, record.output_floor(1000.0)
            await stream.aclose()

        assert not hedged.backup_won
        assert ran == ["backup"]  # it was raced, and reported
        # What the primary reported after it won, read in the caller's task, is
        # its own; the backup's reasoning floors nothing it did not relay.
        assert usage == {"prompt_tokens": 900, "completion_tokens": 7}
        assert floor == NO_FLOOR
        assert record.hidden_reasoning is False


# ===========================================================================
# TestNonStreamingBackupPhaseTracking
# ===========================================================================


@pytest.mark.unit
class TestNonStreamingBackupPhaseTracking:
    """Verify that cancel+relaunch only happens during backup's sleep phase."""

    @pytest.mark.asyncio
    async def test_backup_past_sleep_not_cancelled(self):
        """When primary fails after backup has passed its sleep phase, backup continues."""
        sink = _FakeEventSink()
        # Primary sleeps 0.15s then fails.
        primary = _make_fake_adapter(
            provider="fail-primary",
            chat_delay=0.15,
            chat_error=RuntimeError("primary failed"),
        )
        # Backup: h*=0.01s (passes sleep almost immediately), then takes 0.3s.
        backup = _make_fake_adapter(
            provider="good-backup",
            chat_delay=0.3,
            chat_result={"source": "backup"},
        )
        hedged = HedgedAdapter(
            primary=primary,
            backup=backup,
            hedge_threshold_sec=0.01,  # Very short -> backup passes sleep fast
            event_sink=sink,
        )
        import time as _time

        start = _time.monotonic()
        result = await hedged.chat_completion([{"role": "user", "content": "hi"}])
        elapsed = _time.monotonic() - start

        assert result["source"] == "backup"
        # Backup was NOT cancelled and relaunched -- it continued its in-flight request.
        # Total time ~ 0.3s (backup's delay), not 0.15 + 0.3 = 0.45s (relaunch).
        assert elapsed < 0.6, f"Expected backup to continue, took {elapsed:.2f}s"
        assert ("test:fail-primary", "RuntimeError") in sink.failures
        assert "test:good-backup" in sink.successes
